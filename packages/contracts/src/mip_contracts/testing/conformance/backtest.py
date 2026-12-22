"""Shared conformance checks for Phase 8.4 backtest stores.

One suite, two stores. Ordering, idempotency, lease recovery, append-only history, and
typed failures have to behave identically in ``InMemoryStore`` and ``PostgresStore``, so
this module is the only place those expectations are written down.

Every value below is fixture-scoped ``synthetic`` origin, which the Phase 8.3 class matrix
pins to non-production use.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_contracts.backtest import (
    BACKTEST_ENGINE_VERSION,
    BacktestCohortSpec,
    BacktestFeatureBinding,
    BacktestLabelClass,
    BacktestLabelExclusion,
    BacktestLabelRecord,
    BacktestMetrics,
    BacktestRunKey,
    BacktestRunReceipt,
    BacktestRunState,
    BacktestStore,
    BacktestVariant,
    CandidateModelVersion,
    ConfidenceInterval,
    LabelExclusionReason,
    MetricValue,
    SourceCompletenessDeclaration,
    backtest_run_id,
    build_backtest_cohort,
    build_candidate_model_version,
    build_snapshot_manifest,
    build_variant_result,
)
from mip_contracts.first_party import OriginClass
from mip_contracts.source_chassis import EvidenceScope

_CUTOFF = datetime(2025, 1, 1, tzinfo=UTC)
_WINDOW_END = datetime(2025, 12, 31, tzinfo=UTC)
_TOKEN = "1" * 64
_OTHER_TOKEN = "2" * 64


def conformance_cohort(seed: str = "conformance-seed") -> BacktestCohortSpec:
    return build_backtest_cohort(
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        feature_source_ids=("conformance-pos",),
        label_source_ids=("conformance-crm",),
        cutoff_at=_CUTOFF,
        label_window_start=_CUTOFF,
        label_window_end=_WINDOW_END,
        label_classes=(
            BacktestLabelClass.post_private_joiner,
            BacktestLabelClass.general_pool,
        ),
        label_state_map={"converted": BacktestLabelClass.post_private_joiner},
        completeness=(
            SourceCompletenessDeclaration(
                declaration_ref="conformance-coverage-v1",
                source_id="conformance-crm",
                label_class=BacktestLabelClass.post_private_joiner,
                window_start=_CUTOFF,
                window_end=_WINDOW_END,
                complete=True,
            ),
        ),
        feature_binding=BacktestFeatureBinding(
            binding_version="conformance-binding-v1",
            slot_map={"pos_transaction": "visit_frequency"},
        ),
        seed=seed,
        bootstrap_resamples=8,
        top_k=2,
    )


def _metrics(variant: BacktestVariant) -> BacktestMetrics:
    return BacktestMetrics(
        variant=variant,
        cohort_size=2,
        joiner_count=1,
        declined_count=0,
        general_pool_count=1,
        identity_hold_count=0,
        values=(
            MetricValue(
                name="joiner_vs_pool_separation",
                value=1.0,
                interval=ConfidenceInterval(low=1.0, high=1.0, resamples=8, seed="conformance"),
            ),
            MetricValue(
                name="joiner_vs_declined_separation",
                supportable=False,
                note="the cohort has no pitched-and-declined label",
            ),
        ),
        per_source_fill_rate={"conformance-pos": 1.0},
        tier_calibration={"B": 0.5},
    )


def check_backtest_store(store: BacktestStore) -> None:
    """Assert one store implements the whole Phase 8.4 seam identically."""

    spec = conformance_cohort()
    assert store.put_backtest_cohort(spec) == spec
    assert store.put_backtest_cohort(spec) == spec  # idempotent
    assert store.backtest_cohort(spec.cohort_id) == spec
    assert store.backtest_cohort("backtest-cohort-" + "0" * 64) is None

    other = conformance_cohort(seed="another-seed")
    assert other.cohort_id != spec.cohort_id

    record = BacktestLabelRecord(
        cohort_id=spec.cohort_id,
        household_ref="hh-conformance-1",
        subject_node_id="first-party-subject-conformance",
        label_class=BacktestLabelClass.post_private_joiner,
        label_time=datetime(2025, 6, 1, tzinfo=UTC),
        label_source_ref="first-party-revision-conformance",
        completeness_ref="conformance-coverage-v1",
    )
    exclusion = BacktestLabelExclusion(
        cohort_id=spec.cohort_id,
        subject_ref="first-party-subject-unknown",
        reason=LabelExclusionReason.unknown_label,
        detail="pipeline class 'closed_other' is not an admitted label",
    )
    store.put_backtest_labels(spec.cohort_id, (record,), (exclusion,))
    store.put_backtest_labels(spec.cohort_id, (record,), (exclusion,))  # idempotent replay
    assert store.backtest_labels(spec.cohort_id) == (record,)
    assert store.backtest_label_exclusions(spec.cohort_id) == (exclusion,)

    manifest = build_snapshot_manifest(
        cohort_id=spec.cohort_id,
        cutoff_at=_CUTOFF,
        household_refs=("hh-conformance-1", "hh-conformance-2"),
        revision_ids=("first-party-revision-conformance",),
        fact_ids=("first-party-revision-conformance",),
        slot_ids=("hh-conformance-1:visit_frequency",),
        mapping_approval_refs=("a" * 64,),
        completeness_refs=("conformance-coverage-v1",),
        exclusion_counts={"unbound_event_kind": 1},
    )
    assert store.put_backtest_snapshot_manifest(manifest) == manifest
    assert store.put_backtest_snapshot_manifest(manifest) == manifest
    assert store.backtest_snapshot_manifest(manifest.content_checksum) == manifest
    assert store.backtest_snapshot_manifest("0" * 64) is None

    variants = (BacktestVariant.research_free, BacktestVariant.research_inclusive)
    key = BacktestRunKey(
        cohort_checksum=spec.content_checksum,
        snapshot_checksum=manifest.content_checksum,
        engine_version=BACKTEST_ENGINE_VERSION,
        variants=variants,
        seed=spec.seed,
    )
    run_id = backtest_run_id(key)
    started = datetime.now(tz=UTC)
    receipt = BacktestRunReceipt(
        run_id=run_id,
        key=key,
        state=BacktestRunState.running,
        claim_token=_TOKEN,
        lease_expires_at=started + timedelta(seconds=900),
        started_at=started,
    )
    claimed = store.claim_backtest_run(receipt)
    assert claimed is not None and claimed.state is BacktestRunState.running

    # A second live claimant on the same identity is refused, not queued.
    contender = receipt.model_copy(update={"claim_token": _OTHER_TOKEN})
    assert store.claim_backtest_run(contender) is None
    # The owner re-entering finds its own live claim.
    assert store.claim_backtest_run(receipt) is not None

    results = tuple(
        build_variant_result(
            run_id=run_id,
            variant=variant,
            metrics=_metrics(variant),
            scored_household_count=2,
            excluded_slot_count=0,
        )
        for variant in variants
    )
    completed = store.complete_backtest_run(
        run_id,
        _TOKEN,
        results,
        household_count=2,
        label_count=1,
        exclusion_count=1,
    )
    assert completed.state is BacktestRunState.complete
    assert completed.claim_token is None
    assert completed.variant_count == 2
    assert store.backtest_results(run_id) == results
    assert store.backtest_run(run_id) == completed

    # Re-entry against a completed identity returns the receipt and duplicates nothing.
    assert store.claim_backtest_run(receipt) == completed
    assert store.backtest_results(run_id) == results

    # Completing an unclaimed run is a typed failure, not a silent no-op.
    try:
        store.complete_backtest_run(
            run_id, _TOKEN, results, household_count=2, label_count=1, exclusion_count=1
        )
    except (ValueError, Exception) as exc:  # noqa: BLE001 - both stores raise, types differ
        assert exc is not None
    else:
        raise AssertionError("completing a run without a live claim must fail")

    candidate = build_candidate_model_version(
        run_id=run_id,
        cohort_id=spec.cohort_id,
        cutoff_at=_CUTOFF,
        variant=BacktestVariant.research_free,
        engine_version=BACKTEST_ENGINE_VERSION,
        tier_thresholds={"A": 40.0, "B": 30.0, "C": 20.0},
        cross_validated_folds=2,
    )
    assert candidate.promoted is False
    assert store.put_candidate_model_version(candidate) == candidate
    assert store.put_candidate_model_version(candidate) == candidate
    assert store.candidate_model_version(candidate.candidate_version_id) == candidate
    assert store.candidate_model_versions_for_run(run_id) == (candidate,)
    # There is no promotion method on the backtest seam, and nothing anywhere takes a
    # backtest candidate as the thing to promote.
    #
    # Phase 8.7 added the operator promotion ledger this repository was always going to
    # grow, so the check is scoped to what Phase 8.4 actually owns rather than to the word
    # "promote" appearing anywhere on the facade. What 8.4 guarantees is unchanged and is
    # asserted precisely: a `CandidateModelVersion` is structurally unpromotable — it has
    # no promotion verb of its own, and 8.7's ledger promotes a content-addressed
    # `ModelPayload`, never one of these rows.
    assert not any("promote" in name for name in dir(BacktestStore) if not name.startswith("_")), (
        "the Phase 8.4 backtest store seam offers no candidate promotion"
    )
    for name in dir(store):
        if name.startswith("_") or "promot" not in name:
            continue
        method = getattr(type(store), name, None)
        hints = getattr(method, "__annotations__", {}) or {}
        assert CandidateModelVersion not in hints.values(), (
            f"{name} accepts a Phase 8.4 candidate; those are structurally unpromoted"
        )


__all__ = ["check_backtest_store", "conformance_cohort"]
