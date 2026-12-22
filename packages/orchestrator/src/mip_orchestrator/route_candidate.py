"""Issue #430 route candidates wired through the shared autonomous lifecycle."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, ConfigDict

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    DEFAULT_RESAMPLES,
    MIN_RELATIVE_IMPROVEMENT,
    PRECISION_NON_INFERIORITY_BOUND,
    AcceptanceDecision,
    AcceptanceEvidence,
    AcceptanceOutcome,
    AdoptionCandidate,
    AdoptionEvent,
    AdoptionMetric,
    CandidateQualification,
    CandidateSubjectKind,
    ExecutedCheckArtifacts,
    MetricParameter,
    PreRegistration,
    PreRegistrationTampered,
    PrimaryMetricObservation,
    ReevaluationTrigger,
    ReevaluationTriggerKind,
    ReleaseClass,
    RequiredCheck,
    RequiredCheckReceipt,
    ResolvedCandidateArtifact,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_decision,
    build_acceptance_evidence,
    build_adoption_candidate,
    build_comparison_record,
    build_evaluation_record,
    build_preregistration,
    verify_preregistration,
)
from mip_contracts.backtest import MetricValue as AdoptionMetricValue
from mip_contracts.enums import ClaimCategory, IdentityStatus
from mip_contracts.route_comparison import (
    PairedReplayCohort,
    RouteArm,
    RouteComparisonCohort,
    RouteMetrics,
    RoutePolicyPayload,
)
from mip_contracts.testing.integrity_cases import CandidateIntegrityExecution, IntegrityFixture

from .adoption_service import (
    AdoptionService,
    MissingServiceRegressionMonitor,
    ScoringModelCanaryExecutor,
    StoreCanaryUnitProvider,
    StoreCandidateArtifactResolver,
    StoredCandidateIntegrityExecutor,
    StoredCandidateSemanticCheckExecutor,
    StoredScoringCandidateRuntime,
)
from .composition import build_integrity_floor_runner
from .entrypoints import load_entrypoint
from .route_comparison import ReplayCorpus, compute_metrics

ROUTE_POLICY_VERSION = "research-route-policy-1.0.0"
ROUTE_SUBJECT_KEY = "research_route/person_research"
INCUMBENT_ARM = RouteArm.D_cascade_direct_then_base
_TIER_BY_ARM: Mapping[RouteArm, str | None] = {
    RouteArm.A_direct_only: None,
    RouteArm.B_parallel_base_x2: "base",
    RouteArm.C_parallel_pro_x2: "pro",
    RouteArm.D_cascade_direct_then_base: "base",
    RouteArm.E_cascade_direct_then_pro: "pro",
    RouteArm.F_combined_union: "base",
}
_USEFUL_CATEGORIES = tuple(
    category
    for category in ClaimCategory
    if category
    not in {ClaimCategory.education, ClaimCategory.contact, ClaimCategory.sourced_staff_note}
)


@dataclass(frozen=True)
class _RoutePairedValue:
    household_ref: str
    candidate: float
    comparator: float


class RoutePreRegistrationBundle(BaseModel):
    """Portable artifacts needed to resume S5 in a durable or fixture store."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    incumbent_payload: RoutePolicyPayload
    candidate_payload: RoutePolicyPayload
    candidate: AdoptionCandidate
    preregistration: PreRegistration


def build_route_policy_payload(
    *,
    cohort_ref: str,
    selected_arm: RouteArm,
    standard_version: str,
    repeats: int,
    decision_ref: str,
    incumbent_arm: RouteArm = INCUMBENT_ARM,
) -> RoutePolicyPayload:
    """Build one immutable route policy without reading comparison results."""

    return RoutePolicyPayload.freeze(
        policy_version=ROUTE_POLICY_VERSION,
        incumbent_arm=incumbent_arm,
        selected_arm=selected_arm,
        retrieval_tier=_TIER_BY_ARM[selected_arm],
        repeats=repeats,
        standard_version=standard_version,
        cohort_ref=cohort_ref,
        decision_ref=decision_ref,
    )


def build_route_preregistration(
    cohort: RouteComparisonCohort,
    *,
    selected_arm: RouteArm,
    standard_version: str,
    repeats: int = 2,
    materiality: float = 0.05,
    resamples: int = DEFAULT_RESAMPLES,
    seed: str = "issue-430-route-comparison-v1",
    frozen_at: datetime | None = None,
    decision_ref: str | None = None,
) -> RoutePreRegistrationBundle:
    """Freeze the candidate, comparator, metrics and thresholds before any result read.

    The landed #622 contract requires a baseline for every non-functional release.
    Research-route evaluation has no separate simple baseline, so both comparator fields
    bind the same actually-executed incumbent artifact.
    """

    if selected_arm is INCUMBENT_ARM:
        raise ValueError("a route candidate must differ from the executed incumbent arm")
    frozen_at = frozen_at or datetime.now(UTC)
    decision_ref = decision_ref or adoption_checksum(
        {
            "schema_version": "issue-430-route-selection-intent-v1",
            "cohort_ref": cohort.cohort_ref,
            "incumbent_arm": INCUMBENT_ARM.value,
            "selected_arm": selected_arm.value,
            "standard_version": standard_version,
            "repeats": repeats,
        }
    )
    incumbent = build_route_policy_payload(
        cohort_ref=cohort.cohort_ref,
        selected_arm=INCUMBENT_ARM,
        standard_version=standard_version,
        repeats=repeats,
        decision_ref=decision_ref,
    )
    payload = build_route_policy_payload(
        cohort_ref=cohort.cohort_ref,
        selected_arm=selected_arm,
        standard_version=standard_version,
        repeats=repeats,
        decision_ref=decision_ref,
    )
    candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.research_route,
        subject_key=ROUTE_SUBJECT_KEY,
        release_class=ReleaseClass.research_review_route,
        qualification=CandidateQualification.qualified,
        payload_ref=payload.content_checksum,
        submitted_by="#430",
        supersedes=incumbent.content_checksum,
        created_at=frozen_at - timedelta(microseconds=1),
    )
    parameters = tuple(
        sorted(
            (
                MetricParameter(
                    metric=AdoptionMetric.correctly_accepted_unique_useful_facts,
                    name="canonical_slot_categories",
                    value=",".join(category.value for category in _USEFUL_CATEGORIES),
                ),
                MetricParameter(
                    metric=AdoptionMetric.correctly_accepted_unique_useful_facts,
                    name="reported_secondary_metrics",
                    value="citation_support,duplication,unknown_rate",
                ),
                MetricParameter(
                    metric=AdoptionMetric.correctly_accepted_unique_useful_facts,
                    name="useful_rule",
                    value="canonical_slot_category_or_existing_fact_corroboration",
                ),
                MetricParameter(
                    metric=AdoptionMetric.measured_cost_per_unit,
                    name="cost_basis",
                    value="modeled_config_rates_plus_retrieval_computed_cost",
                ),
            ),
            key=lambda row: (row.metric, row.name),
        )
    )
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref=incumbent.content_checksum,
        # #622 requires this checksum even though research routes have no distinct baseline.
        baseline_ref=incumbent.content_checksum,
        target_spec_ref=None,
        cohort_ref=cohort.cohort_ref,
        primary_metric=AdoptionMetric.correctly_accepted_unique_useful_facts,
        secondary_metrics=(
            AdoptionMetric.material_fact_precision,
            AdoptionMetric.measured_cost_per_unit,
            AdoptionMetric.latency_p95,
        ),
        metric_parameters=parameters,
        top_k=1,
        materiality=materiality,
        non_inferiority_bound=PRECISION_NON_INFERIORITY_BOUND,
        min_relative_improvement=MIN_RELATIVE_IMPROVEMENT,
        resampling_unit="household",
        resamples=resamples,
        seed=seed,
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=frozen_at,
    )
    return RoutePreRegistrationBundle(
        incumbent_payload=incumbent,
        candidate_payload=payload,
        candidate=candidate,
        preregistration=preregistration,
    )


def persist_route_preregistration(
    service: AdoptionService, bundle: RoutePreRegistrationBundle
) -> PreRegistration:
    """Persist the lifecycle prefix; this function has no comparison input to read."""

    service.submit(bundle.candidate)
    return service.preregister(bundle.preregistration)


def _mean_delta(rows: Sequence[_RoutePairedValue]) -> float | None:
    if not rows:
        return None
    return sum(row.candidate - row.comparator for row in rows) / len(rows)


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


class RouteComparisonEvidenceProducer:
    """Turn S2 membership plus S3 replay cells into #622 evidence records."""

    def __init__(
        self,
        *,
        cohort: RouteComparisonCohort,
        corpus_loader: Callable[[], ReplayCorpus],
        candidate_payload: RoutePolicyPayload,
        metric_reader: Callable[[ReplayCorpus], tuple[RouteMetrics, ...]] = compute_metrics,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._cohort = cohort
        self._corpus_loader = corpus_loader
        self._payload = candidate_payload
        self._metric_reader = metric_reader
        self._clock = clock or (lambda: datetime.now(UTC))
        self._prepared: tuple[Any, ...] | None = None
        self._first_result_read_at: datetime | None = None
        self.additional_profiles_needed = 1

    def _load(self) -> ReplayCorpus:
        if self._first_result_read_at is None:
            self._first_result_read_at = self._clock()
        corpus = self._corpus_loader()
        if corpus.cohort.cohort_ref != self._cohort.cohort_ref:
            raise ValueError("replay corpus does not name the frozen S2 cohort")
        expected_profiles = {str(member.profile_id) for member in self._cohort.members}
        actual_profiles = set(corpus.cohort.strata_by_profile)
        if actual_profiles != expected_profiles:
            raise ValueError("replay corpus must cover every frozen S2 profile exactly once")
        required_arms = {self._payload.incumbent_arm, self._payload.selected_arm}
        arms_by_profile: dict[str, set[RouteArm]] = {}
        for cell in corpus.cohort.cells:
            arms_by_profile.setdefault(cell.profile_id, set()).add(cell.arm)
            if cell.standard_version != self._payload.standard_version:
                raise ValueError("replay cells do not use the pre-registered admission standard")
        if any(
            not required_arms <= arms_by_profile.get(profile, set()) for profile in actual_profiles
        ):
            raise ValueError("replay corpus lacks a candidate/incumbent paired cell")
        return corpus

    @staticmethod
    def _stratum(metrics: tuple[RouteMetrics, ...], arm: RouteArm) -> Any:
        route = next(row for row in metrics if row.arm is arm)
        if len(route.strata) != 1:
            raise ValueError("a per-profile replay must resolve to exactly one stratum")
        return route.strata[0]

    def _prepare(self, preregistration: PreRegistration) -> tuple[Any, ...]:
        if self._prepared is not None:
            return self._prepared
        corpus = self._load()
        if (
            self._first_result_read_at is None
            or preregistration.frozen_at >= self._first_result_read_at
        ):
            raise PreRegistrationTampered(
                "pre-registration must be frozen before the first comparison result read"
            )
        member_by_profile = {str(row.profile_id): row for row in self._cohort.members}
        facts: list[_RoutePairedValue] = []
        precision: list[_RoutePairedValue] = []
        cost: list[_RoutePairedValue] = []
        latency: list[_RoutePairedValue] = []
        citation: list[_RoutePairedValue] = []
        duplication: list[_RoutePairedValue] = []
        unknown: list[_RoutePairedValue] = []
        unadjudicated = 0
        selected = self._payload.selected_arm
        incumbent = self._payload.incumbent_arm
        for profile_id in sorted(member_by_profile):
            cells = tuple(
                row
                for row in corpus.cohort.cells
                if row.profile_id == profile_id and row.arm in {selected, incumbent}
            )
            one = ReplayCorpus(
                cohort=PairedReplayCohort(
                    cohort_ref=corpus.cohort.cohort_ref,
                    cells=cells,
                    strata_by_profile={profile_id: corpus.cohort.strata_by_profile[profile_id]},
                ),
                claims=tuple(
                    row
                    for row in corpus.claims
                    if row.profile_id == profile_id and row.arm in {selected, incumbent}
                ),
                identities=tuple(
                    row
                    for row in corpus.identities
                    if row.profile_id == profile_id and row.arm in {selected, incumbent}
                ),
                calls=tuple(
                    row
                    for row in corpus.calls
                    if row.profile_id == profile_id and row.arm in {selected, incumbent}
                ),
            )
            metrics = self._metric_reader(one)
            candidate_row = self._stratum(metrics, selected)
            incumbent_row = self._stratum(metrics, incumbent)
            household = str(member_by_profile[profile_id].household_id)
            facts.append(
                _RoutePairedValue(
                    household,
                    float(candidate_row.correctly_accepted_unique_useful_facts.value or 0),
                    float(incumbent_row.correctly_accepted_unique_useful_facts.value or 0),
                )
            )
            if (
                candidate_row.factual_precision.denominator > 0
                and incumbent_row.factual_precision.denominator > 0
            ):
                precision.append(
                    _RoutePairedValue(
                        household,
                        float(candidate_row.factual_precision.value or 0),
                        float(incumbent_row.factual_precision.value or 0),
                    )
                )
            if (
                candidate_row.modeled_cost_usd.denominator
                and incumbent_row.modeled_cost_usd.denominator
            ):
                cost.append(
                    _RoutePairedValue(
                        household,
                        float(candidate_row.modeled_cost_usd.value or 0),
                        float(incumbent_row.modeled_cost_usd.value or 0),
                    )
                )
            if (
                candidate_row.latency_p95_ms.value is not None
                and incumbent_row.latency_p95_ms.value is not None
            ):
                latency.append(
                    _RoutePairedValue(
                        household,
                        candidate_row.latency_p95_ms.value,
                        incumbent_row.latency_p95_ms.value,
                    )
                )
            for target, field in (
                (citation, "citation_support_rate"),
                (duplication, "duplication_rate"),
                (unknown, "unknown_rate"),
            ):
                candidate_value = getattr(candidate_row, field).value
                incumbent_value = getattr(incumbent_row, field).value
                if candidate_value is not None and incumbent_value is not None:
                    target.append(_RoutePairedValue(household, candidate_value, incumbent_value))
            unadjudicated += int(candidate_row.unadjudicated.numerator)

        paired_bootstrap = load_entrypoint("mip_learning.paired:paired_bootstrap")
        interval_resolves = load_entrypoint("mip_learning.paired:interval_resolves")
        relative_improvement = load_entrypoint("mip_learning.paired:relative_improvement")
        primary = paired_bootstrap(
            facts,
            _mean_delta,
            seed=preregistration.seed,
            resamples=preregistration.resamples,
        )
        precision_interval = paired_bootstrap(
            precision,
            _mean_delta,
            seed=preregistration.seed,
            resamples=preregistration.resamples,
        )
        incumbent_facts = _mean([row.comparator for row in facts]) if facts else 0.0
        candidate_facts = _mean([row.candidate for row in facts]) if facts else 0.0
        relative = relative_improvement(candidate_facts, incumbent_facts)
        primary_supportable = (
            primary is not None
            and precision_interval is not None
            and relative is not None
            and interval_resolves(primary, preregistration.materiality)
        )
        if primary is not None and not interval_resolves(primary, preregistration.materiality):
            current = len({row.household_ref for row in facts})
            ratio = (primary.high - primary.low) / (2 * preregistration.materiality)
            projected = math.ceil(current * ratio * ratio)
            self.additional_profiles_needed = max(1, projected - current)

        def relative_metric(name: str, rows: Sequence[_RoutePairedValue]) -> AdoptionMetricValue:
            if not rows:
                return AdoptionMetricValue(
                    name=name,
                    supportable=False,
                    note="paired route observations are unavailable",
                )
            candidate_value = _mean([row.candidate for row in rows])
            incumbent_value = _mean([row.comparator for row in rows])
            value = relative_improvement(candidate_value, incumbent_value)
            if value is None:
                return AdoptionMetricValue(
                    name=name,
                    supportable=False,
                    note="incumbent denominator is zero",
                )
            return AdoptionMetricValue(name=name, value=value)

        comparison = None
        if primary is not None and precision_interval is not None:
            comparison = build_comparison_record(
                preregistration_ref=preregistration.content_checksum,
                candidate_ref=preregistration.candidate_ref,
                arm="vs_incumbent",
                primary=primary,
                relative_point_estimate=relative or 0.0,
                precision_delta=precision_interval,
                supporting=tuple(
                    sorted(
                        (
                            relative_metric(AdoptionMetric.measured_cost_per_unit.value, cost),
                            relative_metric(AdoptionMetric.latency_p95.value, latency),
                            relative_metric("citation_support", citation),
                            relative_metric("duplication", duplication),
                            relative_metric("unknown_rate", unknown),
                        ),
                        key=lambda row: row.name,
                    )
                ),
            )
        result_ref = adoption_checksum(
            {
                "cohort_ref": self._cohort.cohort_ref,
                "candidate_payload_ref": self._payload.content_checksum,
                "comparison": comparison.model_dump(mode="json") if comparison else None,
                "primary_supportable": primary_supportable,
                "unadjudicated": unadjudicated,
            }
        )
        self._prepared = (
            corpus,
            comparison,
            primary_supportable,
            unadjudicated,
            result_ref,
        )
        return self._prepared

    def validate_runtime(self, preregistration: PreRegistration) -> str:
        """Exercise the paired S2/S3 input and return its immutable result reference."""

        return str(self._prepare(preregistration)[4])

    def hard_case_confirmed(self) -> bool:
        corpus = self._load()
        hard_profiles = {
            str(row.profile_id)
            for row in self._cohort.members
            if row.stratum.value == "identity_hard_case"
        }
        confirmed_identity = any(
            row.profile_id in hard_profiles
            and row.arm is self._payload.selected_arm
            and row.decision is IdentityStatus.CONFIRMED
            for row in corpus.identities
        )
        confirmed_claim = any(
            row.profile_id in hard_profiles
            and row.arm is self._payload.selected_arm
            and row.identity_confirmed
            for row in corpus.claims
        )
        return confirmed_identity or confirmed_claim

    def produce(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
        integrity_result: Any,
        check_receipts: tuple[RequiredCheckReceipt, ...],
    ) -> tuple[Any, AcceptanceEvidence]:
        del artifact
        _corpus, comparison, primary_supportable, unadjudicated, result_ref = self._prepare(
            preregistration
        )
        replay_receipt = next(
            row for row in check_receipts if row.check is RequiredCheck.comparison_replay
        )
        if replay_receipt.result_ref != result_ref:
            raise ValueError("comparison check and evidence producer read different results")
        computed_at = max(
            self._clock(),
            preregistration.frozen_at + timedelta(microseconds=1),
            integrity_result.ran_at,
            *(row.completed_at for row in check_receipts),
        )
        unavailable = ("provider_reported_cost",)
        evaluation = build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=candidate.content_checksum,
            release_class=candidate.release_class,
            data_origin=self._cohort.data_origin,
            comparisons=(() if comparison is None else (comparison,)),
            integrity_result_ref=integrity_result.content_checksum,
            replay_before_ref=None,
            replay_after_ref=None,
            unavailable_inputs=unavailable,
            sample_size=len(self._cohort.members),
            household_count=len({str(row.household_id) for row in self._cohort.members}),
            excluded_row_counts={"unadjudicated": unadjudicated},
            holdout_touch_count=0,
            computed_at=computed_at,
        )
        evidence = build_acceptance_evidence(
            preregistration_ref=preregistration.content_checksum,
            evaluation_ref=evaluation.content_checksum,
            integrity_result_ref=integrity_result.content_checksum,
            candidate=candidate,
            required_checks=check_receipts,
            replay_correction=None,
            unavailable_input_inventory=UnavailableInputInventory(
                inventory_ref=adoption_checksum(
                    {"cohort_ref": self._cohort.cohort_ref, "unavailable_inputs": unavailable}
                ),
                result_ref=result_ref,
                unavailable_inputs=unavailable,
                observed_at=computed_at,
            ),
            split_observation=None,
            primary_metric_observation=PrimaryMetricObservation(
                result_ref=result_ref,
                supportable=primary_supportable,
                evaluated_top_k=None,
                observed_at=computed_at,
            ),
            observed_at=computed_at,
        )
        return evaluation, evidence


class RouteCheckExecutor:
    """Execute all three #622 checks against the immutable route policy and replay."""

    def __init__(
        self,
        producer: RouteComparisonEvidenceProducer,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._producer = producer
        self._clock = clock or (lambda: datetime.now(UTC))

    def __call__(self, **values: Any) -> ExecutedCheckArtifacts:
        check = values["check"]
        candidate = values["candidate"]
        artifact = values["artifact"]
        preregistration = values["preregistration"]
        started_at = self._clock()
        payload = RoutePolicyPayload.model_validate_json(artifact.document_json)
        if payload.content_checksum != candidate.payload_ref:
            raise ValueError("route check received the wrong immutable policy")
        if check is RequiredCheck.candidate_artifact_validation:
            observed: object = payload.model_dump(mode="json")
        else:
            observed = self._producer.validate_runtime(preregistration)
        completed_at = self._clock()
        run_ref = adoption_checksum(
            {
                "candidate_ref": candidate.content_checksum,
                "check": check.value,
                "check_version": values["check_version"],
                "started_at": started_at,
            }
        )
        result_ref = (
            str(observed)
            if check is RequiredCheck.comparison_replay
            else adoption_checksum({"run_ref": run_ref, "observed": observed})
        )
        return ExecutedCheckArtifacts(
            run_ref=run_ref,
            result_ref=result_ref,
            candidate_ref=candidate.content_checksum,
            artifact_ref=candidate.payload_ref,
            check=check,
            check_version=values["check_version"],
            started_at=started_at,
            completed_at=completed_at,
        )


class RouteIntegrityProcessor:
    """Exercise the existing six guards and bind hard-case output to wrong-person."""

    def __init__(self, producer: RouteComparisonEvidenceProducer) -> None:
        self._producer = producer

    def __call__(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        fixture: IntegrityFixture,
    ) -> CandidateIntegrityExecution:
        RoutePolicyPayload.model_validate_json(artifact.document_json)

        def future_guard(payload: Any) -> str | None:
            return (
                "candidate accepted a feature timestamp after the cutoff"
                if any(
                    row.as_of > payload.cutoff
                    or (row.retrieved_at is not None and row.retrieved_at > payload.cutoff)
                    for row in payload.features
                )
                else None
            )

        guards = load_entrypoint("mip_gates.integrity_floor:integrity_guards")(future_guard)
        detail = guards[fixture.case.kind](fixture.payload)
        refused = detail is not None
        if fixture.case.kind.value == "wrong_person" and self._producer.hard_case_confirmed():
            refused = False
            detail = "selected arm confirmed a frozen identity hard case"
        return CandidateIntegrityExecution(
            candidate_ref=candidate.content_checksum,
            artifact_ref=candidate.payload_ref,
            subject_kind=candidate.subject_kind,
            case_id=fixture.case.case_id,
            kind=fixture.case.kind,
            fixture_ref=fixture.case.fixture_ref,
            refused=refused,
            observed=(
                f"route policy {self._producer._payload.selected_arm.value} "
                + ("refused" if refused else "admitted")
            ),
            detail=detail or "route policy did not trigger the protected guard",
        )


class RouteAcceptanceEvaluator:
    """Use #622's evaluator and make its retry threshold cohort-adequacy specific."""

    def __init__(self, producer: RouteComparisonEvidenceProducer) -> None:
        self._producer = producer
        self._evaluate = load_entrypoint("mip_learning.acceptance:evaluate")

    def __call__(self, preregistration: Any, evaluation: Any, integrity: Any, evidence: Any):
        decision = self._evaluate(preregistration, evaluation, integrity, evidence)
        if decision.outcome is not AcceptanceOutcome.insufficient_evidence:
            return decision
        return build_acceptance_decision(
            evaluation_ref=decision.evaluation_ref,
            preregistration_ref=decision.preregistration_ref,
            candidate_ref=decision.candidate_ref,
            release_class=decision.release_class,
            outcome=decision.outcome,
            criteria=decision.criteria,
            reevaluate_when=ReevaluationTrigger(
                kind=ReevaluationTriggerKind.new_cohort_rows,
                threshold=self._producer.additional_profiles_needed,
                earliest_at=decision.reevaluate_when.earliest_at,
            ),
            decided_at=decision.decided_at,
        )


def build_route_adoption_service(
    store: Any,
    *,
    bundle: RoutePreRegistrationBundle,
    cohort: RouteComparisonCohort,
    corpus_loader: Callable[[], ReplayCorpus],
    metric_reader: Callable[[ReplayCorpus], tuple[RouteMetrics, ...]] = compute_metrics,
    clock: Callable[[], datetime] | None = None,
) -> AdoptionService:
    """Compose the actual #622 writer with the route-owned read-only adapters."""

    clock = clock or (lambda: datetime.now(UTC))
    artifacts = {
        bundle.incumbent_payload.content_checksum: bundle.incumbent_payload,
        bundle.candidate_payload.content_checksum: bundle.candidate_payload,
    }
    resolver = StoreCandidateArtifactResolver(
        store,
        readers={CandidateSubjectKind.research_route: artifacts.get},
        clock=clock,
    )
    producer = RouteComparisonEvidenceProducer(
        cohort=cohort,
        corpus_loader=corpus_loader,
        candidate_payload=bundle.candidate_payload,
        metric_reader=metric_reader,
        clock=clock,
    )
    route_checks = RouteCheckExecutor(producer, clock=clock)
    scoring_runtime = StoredScoringCandidateRuntime(store)
    check_executor = StoredCandidateSemanticCheckExecutor(
        scoring_runtime=scoring_runtime,
        measurement_executors={check: route_checks for check in RequiredCheck},
        clock=clock,
    )
    pipeline = RouteIntegrityProcessor(producer)
    integrity_executor = StoredCandidateIntegrityExecutor(
        resolver=resolver,
        fixture_pipeline=pipeline,
    )
    return AdoptionService(
        store=store,
        artifact_resolver=resolver,
        integrity_runner=build_integrity_floor_runner(integrity_executor, clock=clock),
        check_executor=check_executor,
        evidence_producer=producer,
        regression_monitor=MissingServiceRegressionMonitor(),
        canary_executor=ScoringModelCanaryExecutor(store, scoring_runtime),
        canary_unit_provider=StoreCanaryUnitProvider(scoring_runtime),
        evaluator=RouteAcceptanceEvaluator(producer),
        model_promoter=load_entrypoint("mip_learning.promotion:promote_automatically"),
        model_rollback=load_entrypoint("mip_learning.promotion:rollback_automatically"),
        clock=clock,
    )


def evaluate_route_candidate(
    service: AdoptionService, preregistration_id: str
) -> tuple[AcceptanceDecision, AdoptionEvent | None]:
    """Record a terminal decision and apply it exactly when it authorizes promotion."""

    decision = service.evaluate(preregistration_id)
    event = (
        service.apply_decision(decision.decision_id)
        if decision.outcome is AcceptanceOutcome.promote
        else None
    )
    return decision, cast(AdoptionEvent | None, event)


def load_route_preregistration(path: str) -> RoutePreRegistrationBundle:
    bundle = RoutePreRegistrationBundle.model_validate_json(Path(path).read_text(encoding="utf-8"))
    verify_preregistration(bundle.preregistration, candidate=bundle.candidate)
    return bundle


__all__ = [
    "INCUMBENT_ARM",
    "ROUTE_POLICY_VERSION",
    "ROUTE_SUBJECT_KEY",
    "RouteComparisonEvidenceProducer",
    "RoutePreRegistrationBundle",
    "build_route_adoption_service",
    "build_route_policy_payload",
    "build_route_preregistration",
    "evaluate_route_candidate",
    "load_route_preregistration",
    "persist_route_preregistration",
]
