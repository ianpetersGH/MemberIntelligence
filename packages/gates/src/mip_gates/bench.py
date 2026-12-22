"""The bench harness — the same assertions, run against raw `12` §4 output.

Functional §8: "the bench assertions become the production research-review gate rather
than being written twice." This module is the seam that makes that literal. It takes the
model-facing JSON — what a provider actually returns, before anything has been persisted —
normalises it into ``contracts`` models, and runs :func:`~mip_gates.assertions.check_research_run`
over it. Nothing is re-implemented here; if a rule changes, both the bench and the gate
change because they are the same function.

Two execution paths, one assertion library:

* **CI** (no node, no API keys, no spend): ``run_bench()`` over the recorded golden
  fixtures from ``contracts.testing``. This is what ``tests/test_bench.py`` executes on
  every push, and it is what proves the harness works end to end.
* **The operator's live bench** (Phase 4.8): ``mip bench`` fans the configured known
  households across configured R2 chains through :func:`run_live_bench`; the injected
  callback is the production research service and its gate. The older ``promptfoo`` shim
  remains a useful raw-payload diagnostic, but is not a second live path.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from mip_contracts.config import (
    AnchorKind,
    AnchorProvenance,
    BenchConfig,
    BenchHousehold,
    BenchTier,
)
from mip_contracts.enums import CallSite, DateStatus, IdentityStatus, RunOutcome
from mip_contracts.errors import LLMRefused, LLMSchemaError, LLMUnavailable, MipError
from mip_contracts.gates import RejectReason
from mip_contracts.ids import ClaimId, HouseholdId, Money, RunId
from mip_contracts.research import (
    PersistedRejectReason,
    ResearchClaim,
    ResearchOutput,
    ResearchRunRecord,
)
from mip_contracts.testing.golden import ADVERSARIAL_RESEARCH_RUNS, GOLDEN_RESEARCH_RUNS
from mip_contracts.timeutil import utc_today

from .assertions import DEFAULT_BLOCKLIST, check_research_run
from .text import normalised_words

BENCH_RUN_ID = RunId("bench-run")
BENCH_HOUSEHOLD = HouseholdId("bench-household")
AMBIGUOUS_FACT_ERROR = "bench_ambiguous_roster_household_wrote_fact"


class AmbiguousRosterFactError(MipError):
    """The safety result that aborts a bench, not merely another metric."""

    def __init__(self, household_id: str, tier: str) -> None:
        self.household_id = household_id
        self.tier = tier
        super().__init__(f"{AMBIGUOUS_FACT_ERROR}: {household_id} on tier {tier}")


@dataclass(frozen=True)
class CitationSample:
    household_id: str
    claim: str
    url: str


@dataclass(frozen=True)
class ProfileBenchMetric:
    """One named adult's bench telemetry before household projection."""

    profile_id: str
    person_id: str
    marginal_spend: Money
    identity_hold: bool
    #: ``None`` means this profile has no operator-owned truth label.
    wrong_person: bool | None = None


@dataclass(frozen=True)
class LiveBenchResult:
    household_id: str
    tier: str
    rank: int
    skipped: bool = False
    skip_reason: str | None = None
    failed: bool = False
    failure_type: str | None = None
    failure_message: str | None = None
    refused: bool = False
    ambiguous_household: bool = False
    identity_status: str | None = None
    disqualified: bool = False
    claim_count: int = 0
    review_state: str | None = None
    review_reasons: tuple[str, ...] = ()
    wrong_person: bool = False
    wrong_person_measurable: bool = False
    wrong_person_exclusion: str | None = None
    profile_metrics: tuple[ProfileBenchMetric, ...] = ()
    household_identity_hold_count: int = 0
    predicate_anchors: tuple[str, ...] = ()
    searches_used: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    truncation_axis: str | None = None
    truncation_mode: str | None = None
    cost: Money = Money(0)
    modeled_cost: Money = Money(0)
    input_cost: Money = Money(0)
    output_cost: Money = Money(0)
    tool_cost: Money = Money(0)
    models_called: tuple[str, ...] = ()
    call_count: int = 0
    latency_seconds: float = 0.0
    cached: bool = False
    citations: tuple[CitationSample, ...] = ()


@dataclass(frozen=True)
class LiveBenchReport:
    results: tuple[LiveBenchResult, ...]
    tier_names: tuple[str, ...]
    ceiling: Money
    spent: Money
    sample_size: int

    @property
    def skipped(self) -> tuple[LiveBenchResult, ...]:
        return tuple(row for row in self.results if row.skipped)

    @property
    def failed(self) -> tuple[LiveBenchResult, ...]:
        return tuple(row for row in self.results if row.failed)

    def to_markdown(self, *, run_date: date) -> str:
        lines = [
            f"# Research bench — {run_date.isoformat()}",
            "",
            (
                f"Matrix status: INCOMPLETE — {len(self.failed)} failed cell(s)"
                if self.failed
                else "Matrix status: COMPLETE"
            ),
            "",
            f"Total marginal spend: ${Decimal(self.spent):.2f} / ${Decimal(self.ceiling):.2f}",
            "",
        ]
        for tier in self.tier_names:
            rows = [row for row in self.results if row.tier == tier]
            ran = [row for row in rows if not row.skipped and not row.failed]
            count = len(ran)
            refused = sum(row.refused for row in ran)
            claims = sum(row.claim_count for row in ran)
            measurable = [row for row in ran if row.wrong_person_measurable]
            wrong = sum(row.wrong_person for row in measurable)
            rejected = [row for row in ran if row.review_state == "rejected"]
            cost = sum((Decimal(row.cost) for row in ran), Decimal(0))
            latency = sum(row.latency_seconds for row in ran)
            samples = _sample_citations(ran, tier=tier, count=self.sample_size)
            lines.extend(
                [
                    f"## Tier: {tier}",
                    "",
                    "### 1. Refusal rate",
                    "",
                    "| Household | Refused |",
                    "| --- | --- |",
                    *(
                        f"| {_cell(row.household_id)} | {'yes' if row.refused else 'no'} |"
                        for row in ran
                    ),
                    f"| **TOTAL ({count})** | **{refused}; {_rate(refused, count)}** |",
                    "",
                    "### 2. Claim count",
                    "",
                    "| Household | Claims |",
                    "| --- | ---: |",
                    *(f"| {_cell(row.household_id)} | {row.claim_count} |" for row in ran),
                    f"| **TOTAL ({count})** | **{claims}; {(claims / count if count else 0):.2f}/run** |",
                    "",
                    "Worst-decile yield (unambiguous households): "
                    f"**{_worst_decile_yield(ran):.2f} claims/run**.",
                    "",
                    "### 3. Citation-validity sample sheet (operator hand check)",
                    "",
                    "| Household | Claim | URL | Valid? | Supports claim? |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            lines.extend(
                f"| {_cell(sample.household_id)} | {_cell(sample.claim)} | "
                f"{_cell(sample.url)} | ☐ | ☐ |"
                for sample in samples
            )
            if not samples:
                lines.append("| — | No claims available to sample | — | ☐ | ☐ |")
            lines.extend(
                [
                    "",
                    "### 4. Wrong-person flags",
                    "",
                    "| Household | Flag |",
                    "| --- | --- |",
                    *(
                        f"| {_cell(row.household_id)} | "
                        f"{'WRONG' if row.wrong_person else 'clear' if row.wrong_person_measurable else 'excluded'} |"
                        for row in ran
                    ),
                    f"| **TOTAL ({len(measurable)})** | **{wrong}; {_rate(wrong, len(measurable))}** |",
                    "",
                    "### 4a. Per-profile identity, hold, and spend",
                    "",
                    "| Household | Profile | Wrong person | Identity hold | Marginal spend |",
                    "| --- | --- | --- | --- | ---: |",
                    *(
                        f"| {_cell(row.household_id)} | {_cell(metric.person_id)} | "
                        f"{'WRONG' if metric.wrong_person else 'clear' if metric.wrong_person is not None else 'unmeasured'} | "
                        f"{'HOLD' if metric.identity_hold else 'clear'} | "
                        f"${Decimal(metric.marginal_spend):.4f} |"
                        for row in ran
                        for metric in row.profile_metrics
                    ),
                    *(
                        f"| {_cell(row.household_id)} | — | legacy single-run surface | — | "
                        f"${Decimal(row.cost):.4f} |"
                        for row in ran
                        if not row.profile_metrics
                    ),
                    "",
                    "Household projected identity holds: "
                    f"**{sum(row.household_identity_hold_count for row in ran)}**.",
                    "",
                    "Household spend and wrong-person flags above are projections of these "
                    "named rows whenever profiles are present; no profile average is used.",
                    "",
                    "Automatic denominator excludes non-operator truth. Excluded households: "
                    + (
                        ", ".join(
                            f"{row.household_id} ({row.wrong_person_exclusion})"
                            for row in ran
                            if not row.wrong_person_measurable
                        )
                        or "none"
                    ),
                    "",
                    "Predicate anchors for operator hand-check: "
                    + (
                        ", ".join(
                            f"{row.household_id}: {', '.join(row.predicate_anchors)}"
                            for row in ran
                            if row.predicate_anchors
                        )
                        or "none"
                    ),
                    "",
                    "### 5. Identity + gate outcome",
                    "",
                    "| Household | Expected ambiguous | Identity | Disqualified | Gate | Reasons | Models called |",
                    "| --- | --- | --- | --- | --- | --- | --- |",
                    *(
                        f"| {_cell(row.household_id)} | {'yes' if row.ambiguous_household else 'no'} | "
                        f"{row.identity_status or '—'} | {'YES' if row.disqualified else 'no'} | "
                        f"{row.review_state or '—'} | {_cell(', '.join(row.review_reasons) or '—')} | "
                        f"{_cell(' → '.join(row.models_called) or 'cache')} |"
                        for row in ran
                    ),
                    f"| **TOTAL ({count})** | — | — | **{sum(row.disqualified for row in ran)}** | "
                    f"**{len(rejected)} rejected; {_rate(len(rejected), count)}** | — | — |",
                    "",
                    "### 6. Reconciled cost + latency",
                    "",
                    "Configured token/search bounds are post-hoc run-shape labels: they can "
                    "stop a later routing call but cannot interrupt a provider call already in "
                    "flight. `overran_bound` names that single-call overrun. The provider "
                    "account/key spend cap is the hard backstop and must be verified before "
                    "live spend (ADR-0016).",
                    "",
                    "| Household | Cached | Calls | Searches | Truncation | Tokens in | Tokens out | Input $ | Output $ | Tool $ | Actual $ | Modeled $ | Latency |",
                    "| --- | --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                    *(
                        f"| {_cell(row.household_id)} | {'yes' if row.cached else 'no'} | "
                        f"{row.call_count} | {row.searches_used} | {_truncation(row)} | "
                        f"{row.tokens_in} | {row.tokens_out} | ${Decimal(row.input_cost):.4f} | "
                        f"${Decimal(row.output_cost):.4f} | ${Decimal(row.tool_cost):.4f} | "
                        f"${Decimal(row.cost):.4f} | ${Decimal(row.modeled_cost):.4f} | "
                        f"{row.latency_seconds:.3f}s |"
                        for row in ran
                    ),
                    f"| **TOTAL ({count})** | — | **{sum(row.call_count for row in ran)}** | "
                    f"**{sum(row.searches_used for row in ran)}** | — | "
                    f"**{sum(row.tokens_in for row in ran)}** | **{sum(row.tokens_out for row in ran)}** | "
                    f"**${sum((Decimal(row.input_cost) for row in ran), Decimal(0)):.4f}** | "
                    f"**${sum((Decimal(row.output_cost) for row in ran), Decimal(0)):.4f}** | "
                    f"**${sum((Decimal(row.tool_cost) for row in ran), Decimal(0)):.4f}** | "
                    f"**${cost:.4f}; ${(cost / count if count else 0):.4f}/run** | "
                    f"**${sum((Decimal(row.modeled_cost) for row in ran), Decimal(0)):.4f}** | "
                    f"**{latency:.3f}s; "
                    f"{(latency / count if count else 0):.3f}s/run** |",
                    "",
                ]
            )
        if self.skipped:
            lines.extend(
                [
                    "## Ceiling holds (ranked)",
                    "",
                    "| Rank | Household | Tier | Reason |",
                    "| ---: | --- | --- | --- |",
                ]
            )
            lines.extend(
                f"| {row.rank} | {_cell(row.household_id)} | {_cell(row.tier)} | "
                f"{_cell(row.skip_reason or '')} |"
                for row in self.skipped
            )
            lines.append("")
        if self.failed:
            lines.extend(
                [
                    "## Failed cells — matrix incomplete",
                    "",
                    "| Rank | Household | Tier | Failure | Message |",
                    "| ---: | --- | --- | --- | --- |",
                ]
            )
            lines.extend(
                f"| {row.rank} | {_cell(row.household_id)} | {_cell(row.tier)} | "
                f"{_cell(row.failure_type or 'unknown')} | "
                f"{_cell(row.failure_message or '')} |"
                for row in self.failed
            )
            lines.append("")
        lines.extend(_identity_stability(self.results, self.tier_names))
        lines.append(f"Recommendation: {_recommendation(self.results, self.tier_names)}")
        lines.append("")
        return "\n".join(lines)


@dataclass(frozen=True)
class BenchCase:
    """One recorded payload plus what the gate is expected to say about it."""

    name: str
    payload: dict[str, Any]
    expect_pass: bool
    expect_codes: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class BenchResult:
    name: str
    passed: bool
    codes: tuple[str, ...]
    expect_pass: bool
    expect_codes: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """The verdict matched, and every reject code the fixture *requires* was produced.

        Superset rather than equality on purpose: a fixture declares the code it exists to
        exercise, and a genuinely bad run is usually bad in more than one way. Extra codes
        are the gate doing its job; a missing one is the gate failing to.
        """
        return self.passed == self.expect_pass and set(self.expect_codes) <= set(self.codes)


@dataclass(frozen=True)
class BenchReport:
    results: list[BenchResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.results)

    @property
    def failures(self) -> list[BenchResult]:
        return [result for result in self.results if not result.ok]

    def as_table(self) -> str:
        lines = [f"{'case':<32} {'verdict':<8} {'ok':<4} reasons"]
        for result in self.results:
            verdict = "pass" if result.passed else "reject"
            lines.append(
                f"{result.name:<32} {verdict:<8} {'yes' if result.ok else 'NO':<4} "
                f"{', '.join(result.codes) or '-'}"
            )
        return "\n".join(lines)


def recorded_bench_cases() -> list[BenchCase]:
    """The golden and adversarial payloads from ``contracts.testing``, as bench cases.

    These are the *recorded* fixtures — the regression half of the bench. The live half
    (step 9) sends the same assertions real provider output.
    """
    cases = [
        BenchCase(
            name=fixture.name,
            payload=fixture.payload,
            expect_pass=fixture.expected_gate_pass,
            expect_codes=fixture.expected_reject_codes,
            note=fixture.note,
        )
        for fixture in (*GOLDEN_RESEARCH_RUNS.values(), *ADVERSARIAL_RESEARCH_RUNS.values())
    ]
    return cases


def run_bench(
    cases: Sequence[BenchCase] | None = None,
    *,
    blocklist: Sequence[str] = DEFAULT_BLOCKLIST,
) -> BenchReport:
    """Execute the gate's assertions over every case. No LLM, no network, no spend."""
    selected = list(cases) if cases is not None else recorded_bench_cases()
    results: list[BenchResult] = []
    for case in selected:
        reasons = assert_research_payload(case.payload, blocklist=blocklist)
        results.append(
            BenchResult(
                name=case.name,
                passed=not reasons,
                codes=tuple(dict.fromkeys(reason.code for reason in reasons)),
                expect_pass=case.expect_pass,
                expect_codes=case.expect_codes,
            )
        )
    return BenchReport(results=results)


def run_live_bench(
    *,
    config: BenchConfig,
    run_case: Callable[[BenchHousehold, BenchTier], Any],
) -> LiveBenchReport:
    """Run the ranked household × tier matrix under one marginal-spend stop.

    ``run_case`` is the research-owned production R2 adapter.  Keeping it injected lets CI
    drive this exact loop with recorded runs and makes a network call impossible in the
    four frozen acceptance tests.
    """
    indexed_households = list(enumerate(config.roster))
    indexed_tiers = list(enumerate(config.tiers))
    queue = [
        (household.rank, tier.rank, hi, ti, household, tier)
        for hi, household in indexed_households
        for ti, tier in indexed_tiers
    ]
    queue.sort(key=lambda item: item[:4])
    spent = Money(0)
    results: list[LiveBenchResult] = []
    for position, (_, _, _, _, household, tier) in enumerate(queue, start=1):
        if Decimal(spent) >= Decimal(config.ceiling_usd_total) or Decimal(spent) + Decimal(
            config.reserve_usd_per_run
        ) > Decimal(config.ceiling_usd_total):
            results.append(
                LiveBenchResult(
                    household_id=household.household_id,
                    tier=tier.name,
                    rank=position,
                    skipped=True,
                    skip_reason="total ceiling reservation reached; held in best-first rank order",
                )
            )
            continue

        try:
            execution = run_case(household, tier)
        except AmbiguousRosterFactError:
            raise
        except (LLMUnavailable, LLMRefused, LLMSchemaError) as exc:
            results.append(
                LiveBenchResult(
                    household_id=household.household_id,
                    tier=tier.name,
                    rank=position,
                    failed=True,
                    failure_type=type(exc).__name__,
                    failure_message=str(exc),
                )
            )
            continue
        run = execution.run
        profile_runs = tuple(getattr(execution, "profile_runs", ())) or (run,)
        # Architecture E.6 is deliberately literal: the bench calls the imported
        # production aggregator. A local copy breaks the identity acceptance test.
        for profile_run in profile_runs:
            check_research_run(profile_run, list(profile_run.claims))
        facts_written = any(_facts_written(execution, profile_run) for profile_run in profile_runs)
        if household.ambiguous and facts_written:
            raise AmbiguousRosterFactError(household.household_id, tier.name)

        # The reservation guard above prevents starting a call that could cross the total
        # ceiling. This remains the honest post-actual backstop for a provider charge that
        # exceeds the conservative generic estimate.
        profile_metrics = _profile_metrics(execution)
        if profile_metrics:
            # The research coordinator has already validated that this is the exact sum
            # of named rows.  Keep the existing household series, but derive it rather
            # than taking an unlabelled/averaged benchmark number.
            cost = Money(sum((row.marginal_spend for row in profile_metrics), Money(0)))
            wrong_values = [
                row.wrong_person for row in profile_metrics if row.wrong_person is not None
            ]
            wrong_person = any(wrong_values) if wrong_values else False
            wrong_person_measurable = bool(wrong_values)
            wrong_person_exclusion = (
                None if wrong_person_measurable else "no operator truth label for profiled adults"
            )
            identity_hold_count = sum(row.identity_hold for row in profile_metrics)
        else:
            cost = Money(getattr(execution, "cost", run.cost))
            wrong_person = _wrong_person(household, run)
            wrong_person_measurable = household.anchor_provenance is AnchorProvenance.operator
            wrong_person_exclusion = (
                None
                if household.anchor_provenance is AnchorProvenance.operator
                else household.anchor_provenance.value
            )
            identity_hold_count = int(run.identity_status is IdentityStatus.AMBIGUOUS)
        spent = Money(Decimal(spent) + Decimal(cost))
        citations = tuple(
            CitationSample(
                household_id=household.household_id,
                claim=claim.claim,
                url=claim.source_url,
            )
            for profile_run in profile_runs
            for claim in profile_run.claims
        )
        results.append(
            LiveBenchResult(
                household_id=household.household_id,
                tier=tier.name,
                rank=position,
                refused=any(
                    profile_run.outcome in {RunOutcome.refused, RunOutcome.exhausted}
                    for profile_run in profile_runs
                ),
                ambiguous_household=household.ambiguous,
                identity_status=(run.identity_status.value if run.identity_status else None),
                disqualified=(
                    household.ambiguous
                    and any(
                        profile_run.identity_status is IdentityStatus.CONFIRMED
                        for profile_run in profile_runs
                    )
                ),
                claim_count=sum(len(profile_run.claims) for profile_run in profile_runs),
                review_state=run.review_state.value,
                review_reasons=tuple(
                    PersistedRejectReason.from_value(reason).display()
                    for profile_run in profile_runs
                    for reason in profile_run.review_reasons
                ),
                wrong_person=wrong_person,
                wrong_person_measurable=wrong_person_measurable,
                wrong_person_exclusion=wrong_person_exclusion,
                profile_metrics=profile_metrics,
                household_identity_hold_count=identity_hold_count,
                predicate_anchors=tuple(
                    anchor.value
                    for anchor in household.truth_anchors
                    if anchor.kind is AnchorKind.predicate
                ),
                searches_used=sum(profile_run.searches_used for profile_run in profile_runs),
                tokens_in=sum(profile_run.tokens_in for profile_run in profile_runs),
                tokens_out=sum(profile_run.tokens_out for profile_run in profile_runs),
                truncation_axis=run.truncation_axis,
                truncation_mode=run.truncation_mode,
                cost=cost,
                modeled_cost=Money(getattr(execution, "modeled_cost", cost)),
                input_cost=Money(getattr(execution, "input_cost", 0)),
                output_cost=Money(getattr(execution, "output_cost", 0)),
                tool_cost=Money(getattr(execution, "tool_cost", 0)),
                models_called=tuple(getattr(execution, "models_called", ())),
                call_count=int(getattr(execution, "call_count", 0)),
                latency_seconds=float(getattr(execution, "latency_seconds", 0.0)),
                cached=bool(getattr(execution, "cached", False)),
                citations=citations,
            )
        )

    return LiveBenchReport(
        results=tuple(results),
        tier_names=tuple(tier.name for tier in config.tiers),
        ceiling=config.ceiling_usd_total,
        spent=spent,
        sample_size=config.citation_sample_size,
    )


def _profile_metrics(execution: Any) -> tuple[ProfileBenchMetric, ...]:
    """Adapt research-owned profile rows without adding a gates→research import edge."""

    metrics = getattr(execution, "profile_metrics", None)
    rows = getattr(metrics, "profiles", ()) if metrics is not None else ()
    return tuple(
        ProfileBenchMetric(
            profile_id=str(row.profile_id),
            person_id=str(row.person_id),
            marginal_spend=Money(row.marginal_spend),
            identity_hold=bool(row.identity_hold),
            wrong_person=(None if row.wrong_person is None else bool(row.wrong_person)),
        )
        for row in rows
    )


def _truncation(row: LiveBenchResult) -> str:
    if row.truncation_axis is None:
        return "none"
    if row.truncation_mode is None:
        return row.truncation_axis
    return f"{row.truncation_axis}/{row.truncation_mode}"


def _facts_written(execution: Any, run: ResearchRunRecord) -> bool:
    explicit = getattr(execution, "facts_written", None)
    return bool(explicit) or bool(
        run.claims_mapped or any(claim.mapped_slot for claim in run.claims)
    )


def _wrong_person(household: BenchHousehold, run: ResearchRunRecord) -> bool:
    if household.anchor_provenance is not AnchorProvenance.operator:
        return False
    if household.ambiguous:
        return run.identity_status is IdentityStatus.CONFIRMED
    if run.identity_status is not IdentityStatus.CONFIRMED:
        # A refusal, NOT_FOUND, or park is incompleteness, not a wrong person.
        return False
    corpus = normalised_words(
        " ".join(
            [
                *run.identity_anchors_used,
                run.narrative,
                *(claim.claim for claim in run.claims),
                *(anchor for claim in run.claims for anchor in claim.anchors),
            ]
        )
    )
    proper_nouns = (
        anchor for anchor in household.truth_anchors if anchor.kind is AnchorKind.proper_noun
    )
    return not all(normalised_words(anchor.value) in corpus for anchor in proper_nouns)


def wrong_person_for_profile(
    household: BenchHousehold,
    run: ResearchRunRecord,
) -> bool | None:
    """Return a named profile's operator-truth outcome for the research bench.

    Non-operator fixtures have no independent truth label, so ``None`` is materially
    different from a clear result.  The research adapter receives this callback from the
    real CLI and stores it in its per-profile metrics before the gate projects household
    values from those rows.
    """

    if household.anchor_provenance is not AnchorProvenance.operator:
        return None
    return _wrong_person(household, run)


def _sample_citations(
    rows: Sequence[LiveBenchResult], *, tier: str, count: int
) -> tuple[CitationSample, ...]:
    candidates = [sample for row in rows for sample in row.citations]
    # ASSUMPTION(Phase 4.8): the spec requires a deterministic sample but names no seed.
    # SHA-256 over stable result fields avoids process-random ``hash()`` and does not let
    # the provider's response order choose which citations the operator inspects.
    candidates.sort(
        key=lambda item: hashlib.sha256(
            f"{tier}|{item.household_id}|{item.claim}|{item.url}".encode()
        ).hexdigest()
    )
    return tuple(candidates[:count])


def _worst_decile_yield(rows: Sequence[LiveBenchResult]) -> float:
    eligible = sorted(row.claim_count for row in rows if not row.ambiguous_household)
    if not eligible:
        return 0.0
    count = max(1, (len(eligible) + 9) // 10)
    return sum(eligible[:count]) / count


def _identity_stability(results: Sequence[LiveBenchResult], tiers: Sequence[str]) -> list[str]:
    households = sorted({row.household_id for row in results if not row.skipped and not row.failed})
    lines = [
        "## Cross-arm identity stability",
        "",
        "| Household | " + " | ".join(_cell(tier) for tier in tiers) + " | Stable? |",
        "| --- | " + " | ".join("---" for _ in tiers) + " | --- |",
    ]
    for household in households:
        statuses = {
            row.tier: row.identity_status or "—"
            for row in results
            if row.household_id == household and not row.skipped and not row.failed
        }
        values = [statuses.get(tier, "—") for tier in tiers]
        observed = {value for value in values if value != "—"}
        lines.append(
            f"| {_cell(household)} | "
            + " | ".join(values)
            + f" | {'yes' if len(observed) <= 1 else 'NO'} |"
        )
    lines.extend(
        ["", "Any `CONFIRMED` result on an expected-ambiguous household disqualifies that arm.", ""]
    )
    return lines


def _rate(numerator: int, denominator: int) -> str:
    return f"{(numerator / denominator if denominator else 0):.1%}"


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _recommendation(results: Sequence[LiveBenchResult], tiers: Sequence[str]) -> str:
    # ASSUMPTION(Phase 4.8): citation validity remains a human verdict, so the automatic
    # line is explicitly provisional. Safety, refusals, claim yield and cost are the only
    # deterministic tie-breakers; the operator makes the routing edit after hand-checking.
    if any(row.failed for row in results):
        return "none; matrix is incomplete, rerun the failed cells before choosing a route"

    def score(tier: str) -> tuple[bool, int, int, int, Decimal, str]:
        rows = [row for row in results if row.tier == tier and not row.skipped and not row.failed]
        return (
            not rows,
            sum(row.wrong_person for row in rows),
            sum(row.refused for row in rows),
            -sum(row.claim_count for row in rows),
            sum((Decimal(row.cost) for row in rows), Decimal(0)),
            tier,
        )

    if not tiers:
        return "no tier ran; configure bench.tiers and have the operator choose after review"
    best = min(tiers, key=score)
    return (
        f"provisional {best}; operator must complete the citation sheet and choose the "
        "default chain with one routing edit"
    )


def assert_research_payload(
    payload: dict[str, Any], *, blocklist: Sequence[str] = DEFAULT_BLOCKLIST
) -> list[RejectReason]:
    """Run the production gate assertions over raw `12` §4 JSON.

    This is the function the ``promptfoo`` Python assert shim calls. Malformed payloads are
    reject reasons, not exceptions: a claim dict with no ``source_date`` key never reaches
    :class:`~mip_contracts.research.ResearchClaim` (whose validator forbids it), so the
    missing-date-field rule is applied to the raw dict before normalisation — which is
    exactly the distinction F3.18 draws between a missing field and an explicit "undated".
    """
    structural = _structural_reasons(payload)
    if structural:
        return structural
    output = ResearchOutput.model_validate(payload)
    run, claims = normalise(output)
    return check_research_run(run, claims, blocklist=blocklist)


def normalise(
    output: ResearchOutput,
    *,
    run_id: RunId = BENCH_RUN_ID,
    household: HouseholdId = BENCH_HOUSEHOLD,
) -> tuple[ResearchRunRecord, list[ResearchClaim]]:
    """Model-facing output -> the persisted shapes the gate asserts over.

    A bench run is not a real run: it has no cost, no cache key that means anything and no
    household. What it does have is exactly the fields the assertions read, which is the
    point — the gate cannot tell a bench run from a production one.
    """
    claims = [
        ResearchClaim(
            claim_id=ClaimId(f"{run_id}-c{index + 1}"),
            run_id=run_id,
            category=item.category,
            state=item.state,
            claim=item.claim,
            source_url=item.source_url,
            source_date=_parse_date(item.source_date),
            date_status=(
                DateStatus.undated if _parse_date(item.source_date) is None else DateStatus.dated
            ),
            confidence=item.confidence,
            anchors=list(item.anchors),
        )
        for index, item in enumerate(output.claims)
    ]
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="bench",
        identity_status=output.identity_status,
        identity_anchors_used=list(output.identity_anchors_used),
        ambiguous_candidates=list(output.ambiguous_candidates),
        outcome=RunOutcome.completed,
        claims=claims,
        claims_returned=len(claims),
        unknowns=list(output.unknowns),
        contradictions=list(output.contradictions),
        sources_checked_but_empty=list(output.sources_checked_but_empty),
        narrative=output.narrative,
        cache_key=f"{household}|bench|{utc_today()}",
    )
    return run, claims


def _structural_reasons(payload: dict[str, Any]) -> list[RejectReason]:
    """The two rules that must be applied to the raw dict, before typing erases them."""
    reasons: list[RejectReason] = []
    claims = payload.get("claims") or []
    for index, claim in enumerate(claims):
        if not isinstance(claim, dict):
            continue
        if "source_date" not in claim:
            reasons.append(
                RejectReason(
                    code="claim_missing_date_field",
                    detail=(
                        f"claim {index} carries no source_date field at all; an explicitly "
                        "'undated' source passes at capped confidence, a missing field is a "
                        "broken run (F3.18)"
                    ),
                )
            )
        if "source_url" not in claim:
            reasons.append(
                RejectReason(
                    code="claim_missing_source_url",
                    detail=f"claim {index} carries no source_url field at all",
                )
            )
    if payload.get("identity_status") == IdentityStatus.AMBIGUOUS.value and not payload.get(
        "ambiguous_candidates"
    ):
        reasons.append(
            RejectReason(
                code="ambiguous_candidates_missing",
                detail="an AMBIGUOUS payload listed no candidate identities (F3.12)",
            )
        )
    return reasons


def _parse_date(raw: str) -> date | None:
    """``"YYYY-MM-DD"`` or the literal ``"undated"`` (`12` §4). Anything unparseable is
    treated as undated rather than raising — the gate's job is a verdict, not a parser
    error."""
    try:
        return date.fromisoformat(raw.strip())
    except (ValueError, AttributeError):
        return None


__all__ = [
    "AMBIGUOUS_FACT_ERROR",
    "AmbiguousRosterFactError",
    "BENCH_HOUSEHOLD",
    "BENCH_RUN_ID",
    "BenchCase",
    "BenchReport",
    "BenchResult",
    "CitationSample",
    "ProfileBenchMetric",
    "LiveBenchReport",
    "LiveBenchResult",
    "assert_research_payload",
    "normalise",
    "recorded_bench_cases",
    "run_bench",
    "run_live_bench",
    "wrong_person_for_profile",
]
