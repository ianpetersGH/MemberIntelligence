"""The Phase 8.4 backtest engine.

The whole package boundary, in one function:

    frozen CohortSpec + LabelContract (checksummed)
      -> as-of snapshot materialization (leakage rails)
      -> two scoring variants (research-free / research-inclusive)
      -> deterministic metrics + seeded bootstrap CIs
      -> machine-readable result, persisted under a bounded lease

``mip_backtest`` is a consumer of the store and of the pure scoring engine. It never calls
a network, an LLM, a connector, a delivery service, or a CRM reader, and it never mutates
production facts, slots, scores, queue rows, renders, or model selection.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from mip_contracts.backtest import (
    BACKTEST_ENGINE_VERSION,
    AsOfSnapshotManifest,
    BacktestCohortSpec,
    BacktestLabelClass,
    BacktestRunKey,
    BacktestRunReceipt,
    BacktestRunState,
    BacktestVariant,
    BacktestVariantResult,
    backtest_run_id,
    build_variant_result,
)
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import SlotState
from mip_contracts.errors import MipError
from mip_contracts.scoring import ScoringEngine
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

from .labels import LabelAssembly, assemble_labels
from .leakage import (
    AsOfFeatureReader,
    assert_labels_are_not_features,
    assert_research_free_variant_excludes_research,
)
from .metrics import ScoredHousehold, calculate_metrics
from .snapshot import AsOfSnapshotSet, materialize_as_of

#: How long one claim owns a run identity before another process may recover it.
LEASE_SECONDS = 900


class BacktestRefused(MipError):
    """A cohort or label contract failure. Raised before any snapshot work happens."""


class BacktestRunClaimed(MipError):
    """Another live claimant owns this run identity."""


@dataclass(frozen=True)
class BacktestRun:
    receipt: BacktestRunReceipt
    spec: BacktestCohortSpec
    manifest: AsOfSnapshotManifest
    labels: LabelAssembly
    results: tuple[BacktestVariantResult, ...]

    def result_for(self, variant: BacktestVariant) -> BacktestVariantResult | None:
        for row in self.results:
            if row.variant is variant:
                return row
        return None


def _variant_snapshots(
    snapshots: tuple[HouseholdSnapshot, ...], variant: BacktestVariant
) -> tuple[HouseholdSnapshot, ...]:
    """For ``research_free``, drop research-contributed slots from the snapshot itself.

    The scoring engine already filters on ``include_research``; dropping them here as well
    means the rail below inspects the object the variant actually scored, not a promise
    about what a flag will do.
    """
    if variant is BacktestVariant.research_inclusive:
        return snapshots
    return tuple(
        snapshot.model_copy(
            update={"slots": [slot for slot in snapshot.slots if not slot.research_contributed]}
        )
        for snapshot in snapshots
    )


class BacktestEngine:
    """Materialize, score, measure, persist. Deterministic given the recorded seed."""

    engine_version = BACKTEST_ENGINE_VERSION

    def __init__(
        self,
        store: Any,
        scorer: ScoringEngine,
        *,
        lease_seconds: int = LEASE_SECONDS,
        now: datetime | None = None,
    ) -> None:
        # ``scorer`` is injected rather than imported: Architecture E.1 lets a component
        # depend on ``contracts`` and nothing else, so the composition root resolves the
        # concrete engine by its configured entry point and hands it in.
        self.store = store
        self.scorer = scorer
        self.lease_seconds = lease_seconds
        self._now = now

    # -- Contract validation, before any snapshot work --------------------------------

    def _validated_spec(self, spec: BacktestCohortSpec) -> BacktestCohortSpec:
        stored = self.store.backtest_cohort(spec.cohort_id)
        if stored is not None and stored != spec:
            raise BacktestRefused("cohort ID collides with a different stored specification")
        try:
            BacktestCohortSpec.model_validate(spec.model_dump(mode="json"))
        except ValueError as exc:  # pragma: no cover - defensive; construction validates
            raise BacktestRefused(f"cohort specification is invalid: {exc}") from exc
        return spec

    def _clock(self) -> datetime:
        return self._now or datetime.now(tz=UTC)

    # -- Public surface ----------------------------------------------------------------

    def run(
        self,
        spec: BacktestCohortSpec,
        *,
        variants: tuple[BacktestVariant, ...] = (
            BacktestVariant.research_free,
            BacktestVariant.research_inclusive,
        ),
        claim_token: str,
    ) -> BacktestRun:
        spec = self._validated_spec(spec)
        self.store.put_backtest_cohort(spec)

        reader = AsOfFeatureReader(self.store)
        snapshot_set = materialize_as_of(self.store, spec, reader=reader)
        labels = assemble_labels(self.store, spec, snapshot_set.manifest.household_refs)
        assert_labels_are_not_features(snapshot_set.admitted_revision_ids, labels.label_source_refs)

        ordered = tuple(sorted(set(variants), key=lambda row: row.value))
        key = BacktestRunKey(
            cohort_checksum=spec.content_checksum,
            snapshot_checksum=snapshot_set.manifest.content_checksum,
            engine_version=self.engine_version,
            variants=ordered,
            seed=spec.seed,
        )
        run_id = backtest_run_id(key)
        started = self._clock()
        requested = BacktestRunReceipt(
            run_id=run_id,
            key=key,
            state=BacktestRunState.running,
            claim_token=claim_token,
            lease_expires_at=started + timedelta(seconds=self.lease_seconds),
            started_at=started,
        )
        claimed = self.store.claim_backtest_run(requested)
        if claimed is None:
            raise BacktestRunClaimed(f"{run_id} is owned by another live claimant")
        if claimed.state is BacktestRunState.complete:
            # A completed identity returns its receipt; result rows are never duplicated.
            return BacktestRun(
                receipt=claimed,
                spec=spec,
                manifest=snapshot_set.manifest,
                labels=labels,
                results=self.store.backtest_results(run_id),
            )

        try:
            self.store.put_backtest_snapshot_manifest(snapshot_set.manifest)
            self.store.put_backtest_labels(spec.cohort_id, labels.records, labels.exclusions)
            results = tuple(
                self._score_variant(run_id, spec, snapshot_set, labels, variant)
                for variant in ordered
            )
        except Exception as exc:
            self.store.fail_backtest_run(run_id, claim_token, f"{type(exc).__name__}: {exc}")
            raise
        receipt = self.store.complete_backtest_run(
            run_id,
            claim_token,
            results,
            household_count=len(snapshot_set.manifest.household_refs),
            label_count=len(labels.records),
            exclusion_count=len(labels.exclusions),
        )
        return BacktestRun(
            receipt=receipt,
            spec=spec,
            manifest=snapshot_set.manifest,
            labels=labels,
            results=results,
        )

    # -- Internals ----------------------------------------------------------------------

    def scored_rows(
        self, spec: BacktestCohortSpec, variant: BacktestVariant
    ) -> tuple[ScoredHousehold, ...]:
        """Re-derive one variant's scored rows from the store, deterministically.

        Used by ``mip backtest tune``, which must not re-persist a run or duplicate a
        result row to obtain the inputs it tunes on.
        """
        snapshot_set = materialize_as_of(self.store, spec, reader=AsOfFeatureReader(self.store))
        labels = assemble_labels(self.store, spec, snapshot_set.manifest.household_refs)
        return self._rows_for_variant(snapshot_set, labels, variant)

    def _rows_for_variant(
        self,
        snapshot_set: AsOfSnapshotSet,
        labels: LabelAssembly,
        variant: BacktestVariant,
    ) -> tuple[ScoredHousehold, ...]:
        include_research = variant is BacktestVariant.research_inclusive
        snapshots = _variant_snapshots(snapshot_set.snapshots, variant)
        if variant is BacktestVariant.research_free:
            assert_research_free_variant_excludes_research(snapshots)

        rows: list[ScoredHousehold] = []
        for snapshot in snapshots:
            household_ref = str(snapshot.household_id)
            label_class = labels.label_for(household_ref)
            if label_class is None:
                # Excluded from every cohort: measured on nothing, coerced into nothing.
                continue
            score = self.scorer.score_household(snapshot, include_research=include_research)
            resolved = [
                slot
                for slot in snapshot.slots
                if slot.applicable and slot.state is not SlotState.UNKNOWN
            ]
            rows.append(
                ScoredHousehold(
                    household_ref=household_ref,
                    fit=score.fit,
                    tier=score.tier.value,
                    label_class=label_class,
                    resolved_slots=len(resolved),
                    # The denominator is the whole slot inventory, not the slots that happen
                    # to be present: a slot the cohort never resolved is exactly what
                    # abstention is supposed to count, and counting only present rows would
                    # report a perfect zero for a snapshot that knows almost nothing.
                    #
                    # Stated rather than implied: applicability *predicates* are evaluated by
                    # `scoring`, which this component may not import (Architecture E.1), so
                    # the denominator is the full inventory and the reported abstention rate
                    # is an upper bound on any narrower applicable set.
                    applicable_slots=len(DEFAULT_SLOT_INVENTORY),
                    identity_hold=any(
                        slot.state is SlotState.CONTRADICTED for slot in snapshot.slots
                    ),
                )
            )
        return tuple(rows)

    def _score_variant(
        self,
        run_id: str,
        spec: BacktestCohortSpec,
        snapshot_set: AsOfSnapshotSet,
        labels: LabelAssembly,
        variant: BacktestVariant,
    ) -> BacktestVariantResult:
        include_research = variant is BacktestVariant.research_inclusive
        rows = self._rows_for_variant(snapshot_set, labels, variant)

        excluded_slots = sum(
            1
            for snapshot in snapshot_set.snapshots
            for slot in snapshot.slots
            if slot.research_contributed
        ) * (0 if include_research else 1)

        metrics = calculate_metrics(
            rows,
            variant=variant,
            seed=spec.seed,
            resamples=spec.bootstrap_resamples,
            top_k=spec.top_k,
            per_source_fill_rate=_fill_rates(spec, snapshot_set),
            # No model, connector, or delivery call happens in this package, so the
            # measured marginal cost of a backtest run is exactly zero. Reported rather
            # than omitted, so the number is auditable instead of assumed.
            measured_cost_usd=0.0,
        )
        return build_variant_result(
            run_id=run_id,
            variant=variant,
            metrics=metrics,
            scored_household_count=len(rows),
            excluded_slot_count=excluded_slots,
        )


def _fill_rates(spec: BacktestCohortSpec, snapshot_set: AsOfSnapshotSet) -> dict[str, float]:
    """Share of cohort households carrying at least one slot from each named source.

    Sources are counted individually so a cohort cannot hide that one feed contributed
    nothing at all — a zero fill rate is a reportable finding, not a rounding error.
    """
    households = snapshot_set.manifest.household_refs
    if not households:
        return {source_id: 0.0 for source_id in spec.feature_source_ids}
    return {
        source_id: sum(
            1 for sources in snapshot_set.sources_by_household.values() if source_id in sources
        )
        / len(households)
        for source_id in spec.feature_source_ids
    }


def general_pool_size(labels: LabelAssembly) -> int:
    return labels.count_of(BacktestLabelClass.general_pool)


__all__ = [
    "LEASE_SECONDS",
    "BacktestEngine",
    "BacktestRefused",
    "BacktestRun",
    "BacktestRunClaimed",
    "general_pool_size",
]
