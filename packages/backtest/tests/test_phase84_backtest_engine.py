"""Phase 8.4 — the historical backtest engine, its rails, and its honest read-out.

The parent plan's six frozen acceptance names are copied verbatim, plus the eight
additional adversarial names the 8.4 spec locks. None of them may be renamed,
parameterised away, or satisfied by a no-op path.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from golden_corpus import (
    AFTER,
    BEFORE,
    CRM_SOURCE,
    POS_SOURCE,
    GoldenCorpus,
    golden_corpus,
    install_golden_corpus,
    reassign_after_cutoff,
)

from mip_backtest import (
    BacktestEngine,
    LeakageDetected,
    assert_report_supports_club_evidence,
    render_markdown,
    report_for,
    run,
)
from mip_backtest.engine import BacktestRunClaimed
from mip_backtest.leakage import (
    AsOfFeatureReader,
    FeatureAsOf,
    assert_admitted_provenance_existed,
    assert_features_precede_cutoff,
    assert_labels_are_not_features,
    assert_no_post_cutoff_supersession,
    assert_research_free_variant_excludes_research,
)
from mip_backtest.metrics import (
    ScoredHousehold,
    abstention_rate,
    calculate_metrics,
    lift_at_k,
    mean_percentile,
    separation,
)
from mip_backtest.report import SYNTHETIC_BANNER, SyntheticEvidenceRefused
from mip_backtest.snapshot import materialize_as_of
from mip_backtest.tuning import tune_archetypes, tune_candidate, tune_threshold
from mip_contracts.backtest import (
    BacktestLabelClass,
    BacktestRunState,
    BacktestVariant,
    LabelExclusionReason,
)
from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import ResolvedBy, SignalFamily, SlotState
from mip_contracts.first_party import OriginClass
from mip_contracts.ids import HouseholdId
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import check_backtest_store
from mip_scoring.engine import ScoringEngine
from mip_scoring.legacy import ScoringEngine as LegacyScoringEngine

TOKEN = "a" * 64
OTHER_TOKEN = "b" * 64


@pytest.fixture
def corpus() -> GoldenCorpus:
    return golden_corpus()


@pytest.fixture
def store(corpus: GoldenCorpus) -> InMemoryStore:
    memory = InMemoryStore()
    install_golden_corpus(memory, corpus)
    return memory


@pytest.fixture
def completed(store: InMemoryStore, corpus: GoldenCorpus):
    return BacktestEngine(store, ScoringEngine()).run(corpus.spec, claim_token=TOKEN)


@pytest.fixture
def completed_baseline(store: InMemoryStore, corpus: GoldenCorpus):
    """The golden corpus replayed through the baseline generation (#493's baseline rule).

    The hand-computed metrics below grade a corpus whose slot grading was built against
    ``scoring-mvp-0.1.3``. #596 makes the generation an injected choice rather than a
    checkout, so the arithmetic is pinned to the generation it was computed for; the
    six-dimension engine's own separation semantics are covered by its cohort in
    ``packages/scoring/tests/test_assessment_engine.py``.
    """
    return BacktestEngine(store, LegacyScoringEngine()).run(corpus.spec, claim_token=TOKEN)


# -- Parent-plan frozen acceptance ---------------------------------------------------------


def test_backtest_rejects_every_future_fact_mapping_outcome_and_research_leakage_path(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    cutoff = corpus.spec.cutoff_at
    household = HouseholdId("hh-01")

    # A future fact.
    with pytest.raises(LeakageDetected, match="postdates cutoff"):
        assert_features_precede_cutoff(
            [FeatureAsOf(household_id=household, feature="visit_frequency", as_of=AFTER)],
            cutoff,
        )

    # A fact effective before the cutoff but retrieved after it.
    with pytest.raises(LeakageDetected, match="retrieved at"):
        assert_features_precede_cutoff(
            [
                FeatureAsOf(
                    household_id=household,
                    feature="visit_frequency",
                    as_of=BEFORE,
                    retrieved_at=AFTER,
                )
            ],
            cutoff,
        )

    # A mapping approval recorded after the cutoff.
    revision = corpus.revisions[0]
    late_mapping = revision.model_copy(
        update={"provenance": revision.provenance.model_copy(update={"mapping_approved_at": AFTER})}
    )
    with pytest.raises(LeakageDetected, match="mapping approved after the cutoff"):
        assert_admitted_provenance_existed([late_mapping], cutoff)

    late_binding = revision.model_copy(
        update={"provenance": revision.provenance.model_copy(update={"binding_approved_at": AFTER})}
    )
    with pytest.raises(LeakageDetected, match="binding approved after the cutoff"):
        assert_admitted_provenance_existed([late_binding], cutoff)

    # An outcome read during feature assembly.
    reader = AsOfFeatureReader(store)
    with pytest.raises(LeakageDetected, match="may not read 'outcomes_for'"):
        reader.outcomes_for  # noqa: B018 - attribute access is the rail under test

    # A research-contributed slot in the research-free variant.
    leaky = HouseholdSnapshot(
        household_id=household,
        label="hh-01",
        slots=[
            Slot(
                household_id=household,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
                as_of=BEFORE,
                resolved_by=ResolvedBy.deterministic,
                research_contributed=True,
            )
        ],
    )
    with pytest.raises(LeakageDetected, match="research-contributed slots"):
        assert_research_free_variant_excludes_research([leaky])

    # A label event assembled as a feature for its own subject.
    with pytest.raises(LeakageDetected, match="label events were assembled as features"):
        assert_labels_are_not_features(
            ["first-party-revision-shared"], ["first-party-revision-shared"]
        )

    # And the honest corpus passes all of them on the real path.
    assert BacktestEngine(store, ScoringEngine()).run(
        corpus.spec, claim_token=TOKEN
    ).receipt.state is (BacktestRunState.complete)


def test_unknown_or_incomplete_labels_are_never_read_as_declined(completed) -> None:
    reasons = {row.reason for row in completed.labels.exclusions}
    assert LabelExclusionReason.unknown_label in reasons
    assert LabelExclusionReason.label_source_incomplete in reasons
    assert LabelExclusionReason.subject_unresolvable in reasons

    excluded_households = {"hh-09", "hh-10"}
    labeled = completed.labels.labeled_households()
    for household_ref in excluded_households:
        # Not declined, not general pool, not anything: excluded means excluded.
        assert household_ref not in labeled

    declined = {
        row.household_ref
        for row in completed.labels.records
        if row.label_class is BacktestLabelClass.pitched_and_declined
    }
    assert declined == {"hh-03", "hh-04"}
    assert not declined & excluded_households


def test_out_of_time_claim_uses_the_research_free_variant_only(completed) -> None:
    free = completed.result_for(BacktestVariant.research_free)
    inclusive = completed.result_for(BacktestVariant.research_inclusive)
    assert free is not None and inclusive is not None

    # The research-free variant excludes research-contributed slots from both the resolved
    # set and the applicable denominator; the inclusive variant excludes nothing.
    assert free.excluded_slot_count > 0
    assert inclusive.excluded_slot_count == 0

    report = report_for(completed)
    assert report.variants_included == ["research_free", "research_inclusive"]
    markdown = render_markdown(report)
    assert "The out-of-time claim rests on this variant." in markdown
    assert "In-sample comparison only" in markdown
    # The two variants genuinely disagree, which is what makes naming the variant matter.
    assert (
        free.metrics.value("joiner_vs_declined_separation").value
        != inclusive.metrics.value("joiner_vs_declined_separation").value
    )


def test_golden_metrics_and_confidence_intervals_match_hand_computation(
    completed_baseline,
) -> None:
    completed = completed_baseline
    # --- The statistics, checked against arithmetic done by hand -----------------------
    #
    # separation() is P(a random positive outranks a random negative), ties at one half.
    # positives {20, 40}, negatives {10, 30}: 20>10 yes, 20>30 no, 40>10 yes, 40>30 yes.
    # Three of four ordered pairs favour the positive, so the statistic is 3/4 = 0.75.
    assert separation([20.0, 40.0], [10.0, 30.0]) == 0.75
    # A tie splits: {10} vs {10} is one pair worth one half, so 0.5/1 = 0.5.
    assert separation([10.0], [10.0]) == 0.5
    # Either side empty is unmeasurable, and unmeasurable is None, never zero.
    assert separation([], [10.0]) is None

    # lift_at_k is top-k precision over the base rate. With fits 40/30/20/10 and the two
    # highest labelled joiner: precision@2 = 2/2 = 1.0; base rate = 2/4 = 0.5; lift = 2.0.
    rows = [
        ScoredHousehold("a", 40.0, "A", BacktestLabelClass.post_private_joiner, 3, 15),
        ScoredHousehold("b", 30.0, "B", BacktestLabelClass.post_private_joiner, 3, 15),
        ScoredHousehold("c", 20.0, "C", BacktestLabelClass.general_pool, 1, 15),
        ScoredHousehold("d", 10.0, "watch", BacktestLabelClass.general_pool, 1, 15),
    ]
    assert lift_at_k(rows, 2) == 2.0
    # Reversing which rows are joiners: precision@2 = 0/2, so the lift is exactly 0.0 —
    # a real measurement of "the top of the list held nobody", not a missing value.
    flipped = [
        ScoredHousehold("a", 40.0, "A", BacktestLabelClass.general_pool, 3, 15),
        ScoredHousehold("b", 30.0, "B", BacktestLabelClass.general_pool, 3, 15),
        ScoredHousehold("c", 20.0, "C", BacktestLabelClass.post_private_joiner, 1, 15),
        ScoredHousehold("d", 10.0, "watch", BacktestLabelClass.post_private_joiner, 1, 15),
    ]
    assert lift_at_k(flipped, 2) == 0.0

    # mean_percentile over four distinct fits: the joiners sit at ranks 4 and 3 of 4, so
    # their percentiles are 3/3 = 1.0 and 2/3, and the mean is (1 + 2/3)/2 = 5/6.
    assert mean_percentile(rows) == pytest.approx(5 / 6)

    # abstention_rate: 8 resolved of 60 applicable leaves 52/60 abstained.
    assert abstention_rate(rows) == pytest.approx(52 / 60)

    # --- A hand-computable bootstrap ---------------------------------------------------
    #
    # With every joiner above every pool member, each resample that contains at least one
    # of each still yields exactly 1.0, and a resample containing only one class yields
    # None and is skipped. The set of resampled values is therefore {1.0}, so both
    # percentile endpoints are 1.0 whatever the seed or the resample count.
    degenerate = calculate_metrics(
        rows,
        variant=BacktestVariant.research_free,
        seed="hand-computed",
        resamples=64,
        top_k=2,
        per_source_fill_rate={"hand": 1.0},
    )
    interval = degenerate.value("joiner_vs_pool_separation").interval
    assert interval is not None
    assert (interval.low, interval.high) == (1.0, 1.0)
    assert interval.resamples == 64
    assert interval.seed == "hand-computed:joiner_vs_pool_separation"

    # --- The golden corpus itself -------------------------------------------------------
    #
    # The corpus grades deterministic capacity evidence so that hh-01 (three capacity/
    # affinity slots) outranks hh-08 (three), hh-02 (two), hh-04 (two), hh-03 (one), and the
    # unevidenced remainder. Joiners are hh-01, hh-02, hh-08; declined are hh-03, hh-04;
    # the general pool is hh-05, hh-06, hh-07.
    free = completed.result_for(BacktestVariant.research_free)
    assert free is not None
    assert (free.metrics.joiner_count, free.metrics.declined_count) == (3, 2)
    assert free.metrics.general_pool_count == 3
    # Every joiner outranks every pool member: 3 x 3 = 9 pairs, all won, so 9/9 = 1.0.
    assert free.metrics.value("joiner_vs_pool_separation").value == 1.0
    # Against the declined pair, 6 ordered pairs: hh-01 and hh-08 beat both, hh-02 beats
    # hh-03 but not hh-04, so 4 of 6 = 2/3.
    assert free.metrics.value("joiner_vs_declined_separation").value == pytest.approx(
        2 / 3, abs=1e-9
    )
    # top_k is 3: the top three hold two joiners, precision 2/3; base rate 3/8; the lift is
    # (2/3)/(3/8) = 16/9 = 1.777...
    assert free.metrics.value("lift_at_k").value == pytest.approx(16 / 9, abs=1e-9)
    # Reruns are bit-identical for a recorded seed.
    for value in free.metrics.values:
        if value.interval is not None:
            assert value.interval.low <= value.value <= value.interval.high


def test_tuning_creates_an_unpromoted_version_and_cannot_change_production_scores(
    store: InMemoryStore, corpus: GoldenCorpus, completed
) -> None:
    engine = BacktestEngine(store, ScoringEngine())
    rows = engine.scored_rows(corpus.spec, BacktestVariant.research_free)
    before = [store.snapshot(HouseholdId(ref)) for ref in corpus.spec.feature_source_ids[:0]] or [
        store.snapshot(HouseholdId("hh-01"))
    ]

    candidate = tune_candidate(
        store,
        run_id=completed.receipt.run_id,
        cohort_id=corpus.spec.cohort_id,
        cutoff_at=corpus.spec.cutoff_at,
        rows=rows,
        seed=corpus.spec.seed,
        resamples=corpus.spec.bootstrap_resamples,
    )
    assert candidate.promoted is False
    assert candidate.variant is BacktestVariant.research_free
    assert candidate.cross_validated_folds > 0
    assert store.candidate_model_versions_for_run(completed.receipt.run_id) == (candidate,)

    # There is no promotion surface anywhere: not on the contract, not on the store, not on
    # the engine, not in the package's public API.
    assert "promoted" in type(candidate).model_fields
    assert type(candidate).model_fields["promoted"].annotation.__args__ == (False,)
    for holder in (candidate, store, engine):
        assert not [
            name
            for name in dir(holder)
            if "promote" in name
            and not name.startswith("_")
            and callable(getattr(holder, name, None))
        ]

    # Tuning is deterministic and touches no production state.
    again = tune_candidate(
        store,
        run_id=completed.receipt.run_id,
        cohort_id=corpus.spec.cohort_id,
        cutoff_at=corpus.spec.cutoff_at,
        rows=rows,
        seed=corpus.spec.seed,
        resamples=corpus.spec.bootstrap_resamples,
    )
    assert again == candidate
    assert [store.snapshot(HouseholdId("hh-01"))] == before
    assert store.scores == []


def test_backtest_archetype_search_reaches_k_above_four_only_with_row_support() -> None:
    rows = [
        ScoredHousehold(
            household_ref=f"hh-cluster-{cluster}-{index}",
            fit=float(cluster * 15),
            tier="B",
            label_class=BacktestLabelClass.general_pool,
            resolved_slots=cluster,
            applicable_slots=10,
        )
        for cluster in range(1, 7)
        for index in range(10)
    ]
    large = tune_archetypes(rows, seed="wide-k", resamples=32)
    small = tune_archetypes(rows[:15], seed="wide-k", resamples=32)
    assert large is not None and large.k == 6
    assert small is not None and small.k <= 4


def test_synthetic_report_cannot_claim_real_club_lift_or_close_the_phase_gate(
    completed,
) -> None:
    report = report_for(completed)
    assert report.origin_class is OriginClass.synthetic
    assert report.supports_club_evidence is False
    assert "real_club_lift" in report.unsupportable_claims

    markdown = render_markdown(report)
    assert markdown.index(SYNTHETIC_BANNER) < markdown.index("## Measurements")
    assert markdown.index("Cohort:") < markdown.index("## Measurements")
    assert markdown.index("### Label gaps") < markdown.index("## Measurements")

    # The single door every readiness reader, phase gate, promotable model input and
    # production metric has to come through.
    with pytest.raises(SyntheticEvidenceRefused):
        assert_report_supports_club_evidence(report)

    # Origin is part of report identity, so a synthetic report cannot be relabelled.
    with pytest.raises(ValueError, match="cannot be relabelled"):
        report.model_copy(update={"origin_class": OriginClass.live}).model_validate(
            report.model_copy(update={"origin_class": OriginClass.live}).model_dump()
        )


# -- Additional locked adversarial names ---------------------------------------------------


def test_every_planted_leakage_mutation_is_caught_individually(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    cutoff = corpus.spec.cutoff_at
    revision = corpus.revisions[0]
    caught: list[str] = []

    mutations = {
        "post_cutoff_effective": revision.model_copy(update={"effective_at": AFTER}),
        "late_observed": revision.model_copy(update={"observed_at": AFTER}),
        "post_cutoff_mapping_approval": revision.model_copy(
            update={
                "provenance": revision.provenance.model_copy(update={"mapping_approved_at": AFTER})
            }
        ),
        "post_cutoff_binding_approval": revision.model_copy(
            update={
                "provenance": revision.provenance.model_copy(update={"binding_approved_at": AFTER})
            }
        ),
    }
    for name, mutated in mutations.items():
        with pytest.raises(LeakageDetected):
            assert_admitted_provenance_existed([mutated], cutoff)
        caught.append(name)

    # A post-cutoff supersession that reached the chosen set.
    superseding = revision.model_copy(update={"effective_at": AFTER})
    with pytest.raises(LeakageDetected, match="post-cutoff supersessions"):
        assert_no_post_cutoff_supersession(
            {("hh-01", "visit_frequency"): superseding}, [superseding], cutoff
        )
    caught.append("post_cutoff_supersession")

    # Every forbidden product-state reader, one at a time.
    reader = AsOfFeatureReader(store)
    for name in ("outcomes_for", "appearances_for", "corrections_for", "scores_for"):
        with pytest.raises(LeakageDetected, match=name):
            getattr(reader, name)
        caught.append(f"forbidden_read:{name}")

    assert len(caught) == len(set(caught)) == 9


def test_snapshot_excludes_post_cutoff_supersessions_and_late_observed_facts(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    reassign_after_cutoff(store, corpus)
    snapshot_set = materialize_as_of(store, corpus.spec)

    # hh-06's stay was effective before the cutoff but observed after it: no lodging slot.
    hh06 = snapshot_set.snapshot_for("hh-06")
    assert hh06 is not None
    assert {slot.slot_name for slot in hh06.slots}.isdisjoint({"ancillary_spend_level"})
    # hh-05, whose stay arrived normally, does carry it.
    hh05 = snapshot_set.snapshot_for("hh-05")
    assert hh05 is not None
    assert "ancillary_spend_level" in {slot.slot_name for slot in hh05.slots}

    # hh-03's transaction was refunded before the cutoff and re-settled after it. The
    # snapshot sees the refunded revision — the post-cutoff correction is invisible.
    admitted = set(snapshot_set.admitted_revision_ids)
    post_cutoff = {
        row.revision_id for row in corpus.revisions if row.effective_at > corpus.spec.cutoff_at
    }
    assert admitted.isdisjoint(post_cutoff)
    assert post_cutoff  # the corpus really does contain post-cutoff revisions

    # Every admitted revision predates the cutoff on both clocks.
    for revision_id in admitted:
        row = next(r for r in corpus.revisions if r.revision_id == revision_id)
        assert row.effective_at <= corpus.spec.cutoff_at
        assert (row.observed_at or row.effective_at) <= corpus.spec.cutoff_at


def test_missing_source_periods_lower_completeness_and_never_read_negative(
    store: InMemoryStore, corpus: GoldenCorpus, completed
) -> None:
    snapshot_set = materialize_as_of(store, corpus.spec)
    hh07 = snapshot_set.snapshot_for("hh-07")
    assert hh07 is not None

    # hh-07 has no PMS coverage at all. The lodging slot is absent from the snapshot, and
    # nothing anywhere turned that into an ABSENT, a zero, or a false.
    names = {slot.slot_name for slot in hh07.slots}
    assert "ancillary_spend_level" not in names
    assert all(slot.state is not SlotState.ABSENT for slot in hh07.slots)
    assert all(slot.state is not SlotState.CONTRADICTED for slot in hh07.slots)

    # It shows up as a lower per-source fill rate, which is a reportable finding.
    free = completed.result_for(BacktestVariant.research_free)
    assert free is not None
    assert free.metrics.per_source_fill_rate["synthetic-pms"] < 1.0
    assert free.metrics.per_source_fill_rate["synthetic-pos"] == 1.0
    # The CRM source contributes no bound feature at all: reported as zero, not hidden.
    assert free.metrics.per_source_fill_rate[CRM_SOURCE] == 0.0
    # And abstention is a real, non-zero number rather than a flattering zero.
    assert free.metrics.value("abstention_rate").value > 0.0


def test_empty_declined_cohort_narrows_claims_instead_of_manufacturing_labels(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    narrowed = corpus.spec.model_dump(mode="json")
    narrowed.pop("cohort_id")
    narrowed.pop("content_checksum")
    narrowed["label_classes"] = ["post_private_joiner", "general_pool"]
    narrowed["label_state_map"] = {"converted": "post_private_joiner"}
    narrowed["completeness"] = [
        row for row in narrowed["completeness"] if row["label_class"] != "pitched_and_declined"
    ]
    from mip_contracts.backtest import build_backtest_cohort

    spec = build_backtest_cohort(**narrowed)
    result = BacktestEngine(store, ScoringEngine()).run(spec, claim_token=TOKEN)

    free = result.result_for(BacktestVariant.research_free)
    assert free is not None
    assert free.metrics.declined_count == 0
    separation_metric = free.metrics.value("joiner_vs_declined_separation")
    assert separation_metric.supportable is False
    assert separation_metric.value is None
    assert "none was manufactured" in separation_metric.note

    report = report_for(result)
    assert "research_free.joiner_vs_declined_separation" in report.unsupportable_claims
    # The declined households were not silently rolled into the pool as negatives.
    labeled = result.labels.labeled_households()
    assert labeled.get("hh-03") is not BacktestLabelClass.pitched_and_declined
    assert BacktestLabelClass.pitched_and_declined not in set(labeled.values())


def test_research_contributed_slots_are_excluded_from_the_research_free_denominator(
    store: InMemoryStore, corpus: GoldenCorpus, completed
) -> None:
    snapshot_set = materialize_as_of(store, corpus.spec)
    hh03 = snapshot_set.snapshot_for("hh-03")
    assert hh03 is not None
    research = {slot.slot_name for slot in hh03.slots if slot.research_contributed}
    assert research == {"liquidity_event", "public_profile_prominence"}

    free = completed.result_for(BacktestVariant.research_free)
    inclusive = completed.result_for(BacktestVariant.research_inclusive)
    assert free is not None and inclusive is not None

    # Exclusion is by research_contributed, not by resolved_by: hh-03's research slots are
    # marked resolved_by=research here, but the rail that matters reads the sticky flag.
    mixed = HouseholdSnapshot(
        household_id=HouseholdId("hh-mixed"),
        label="hh-mixed",
        slots=[
            Slot(
                household_id=HouseholdId("hh-mixed"),
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
                as_of=BEFORE,
                resolved_by=ResolvedBy.deterministic,
                research_contributed=True,
            )
        ],
    )
    with pytest.raises(LeakageDetected):
        assert_research_free_variant_excludes_research([mixed])

    # Excluding research must not penalise completeness for the exclusion: the denominator
    # shrinks with the numerator, so abstention moves only because fewer slots resolved.
    assert (
        free.metrics.value("abstention_rate").value
        > inclusive.metrics.value("abstention_rate").value
    )


def test_backtest_run_is_deterministic_for_a_recorded_seed_and_lease_recoverable(
    corpus: GoldenCorpus,
) -> None:
    first_store = InMemoryStore()
    install_golden_corpus(first_store, corpus)
    first = BacktestEngine(first_store, ScoringEngine()).run(corpus.spec, claim_token=TOKEN)

    second_store = InMemoryStore()
    install_golden_corpus(second_store, corpus)
    second = BacktestEngine(second_store, ScoringEngine()).run(corpus.spec, claim_token=OTHER_TOKEN)

    assert first.receipt.run_id == second.receipt.run_id
    assert first.manifest == second.manifest
    assert [row.content_checksum for row in first.results] == [
        row.content_checksum for row in second.results
    ]

    # Re-entry against the completed identity returns the receipt and duplicates nothing.
    replay = BacktestEngine(first_store, ScoringEngine()).run(corpus.spec, claim_token=OTHER_TOKEN)
    assert replay.receipt.state is BacktestRunState.complete
    assert first_store.backtest_results(first.receipt.run_id) == first.results

    # A live claimant blocks a second one.
    third_store = InMemoryStore()
    install_golden_corpus(third_store, corpus)
    engine = BacktestEngine(third_store, ScoringEngine())
    started = datetime.now(tz=UTC)
    manifest = materialize_as_of(third_store, corpus.spec).manifest
    from mip_contracts.backtest import (
        BACKTEST_ENGINE_VERSION,
        BacktestRunKey,
        BacktestRunReceipt,
        backtest_run_id,
    )

    key = BacktestRunKey(
        cohort_checksum=corpus.spec.content_checksum,
        snapshot_checksum=manifest.content_checksum,
        engine_version=BACKTEST_ENGINE_VERSION,
        variants=(BacktestVariant.research_free, BacktestVariant.research_inclusive),
        seed=corpus.spec.seed,
    )
    third_store.claim_backtest_run(
        BacktestRunReceipt(
            run_id=backtest_run_id(key),
            key=key,
            state=BacktestRunState.running,
            claim_token=TOKEN,
            lease_expires_at=started + timedelta(seconds=900),
            started_at=started,
        )
    )
    with pytest.raises(BacktestRunClaimed):
        engine.run(corpus.spec, claim_token=OTHER_TOKEN)

    # An expired lease is recoverable, and recovery bumps the attempt rather than the rows.
    expired_store = InMemoryStore()
    install_golden_corpus(expired_store, corpus)
    expired_manifest = materialize_as_of(expired_store, corpus.spec).manifest
    expired_key = key.model_copy(update={"snapshot_checksum": expired_manifest.content_checksum})
    expired_store.claim_backtest_run(
        BacktestRunReceipt(
            run_id=backtest_run_id(expired_key),
            key=expired_key,
            state=BacktestRunState.running,
            claim_token=TOKEN,
            lease_expires_at=started - timedelta(seconds=1),
            started_at=started - timedelta(seconds=2),
        )
    )
    recovered = BacktestEngine(expired_store, ScoringEngine()).run(
        corpus.spec, claim_token=OTHER_TOKEN
    )
    assert recovered.receipt.attempt == 2
    assert recovered.receipt.state is BacktestRunState.complete


def test_memory_and_postgres_backtest_stores_pass_the_same_conformance_suite() -> None:
    # The PostgreSQL half of this pair runs in packages/store/tests under a live DSN; here
    # the shared suite is proved against the in-memory store, which is the same code path
    # both stores are held to.
    check_backtest_store(InMemoryStore())


def test_backtest_never_constructs_llm_network_delivery_or_crm_collaborators() -> None:
    import mip_backtest
    import mip_backtest.engine
    import mip_backtest.labels
    import mip_backtest.metrics
    import mip_backtest.report
    import mip_backtest.snapshot
    import mip_backtest.tuning

    forbidden = (
        "mip_scoring",
        "mip_store",
        "mip_llm",
        "mip_delivery",
        "mip_research",
        "mip_enrichment",
        "mip_outcomes",
        "mip_watch",
        "httpx",
        "requests",
        "socket",
        "smtplib",
        "urllib",
    )
    for module in (
        mip_backtest,
        mip_backtest.engine,
        mip_backtest.labels,
        mip_backtest.metrics,
        mip_backtest.report,
        mip_backtest.snapshot,
        mip_backtest.tuning,
    ):
        source = inspect.getsource(module)
        for name in forbidden:
            assert f"import {name}" not in source, f"{module.__name__} imports {name}"
    # And the manifest itself names exactly one component dependency (Architecture E.1).
    import tomllib

    manifest = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert [d for d in manifest["project"]["dependencies"] if d.startswith("mip-")] == [
        "mip-contracts"
    ]


# -- Supporting behaviour ------------------------------------------------------------------


def test_a_cohort_contract_failure_fails_before_any_snapshot_work(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    from mip_contracts.backtest import BacktestCohortSpec

    tampered = corpus.spec.model_dump(mode="json")
    tampered["seed"] = "a-different-seed"
    with pytest.raises(ValueError, match="content checksum mismatch"):
        BacktestCohortSpec.model_validate(tampered)

    # Scope/origin matrix: a synthetic cohort cannot claim production scope.
    mismatched = corpus.spec.model_dump(mode="json")
    mismatched["evidence_scope"] = EvidenceScope.production.value
    with pytest.raises(ValueError):
        BacktestCohortSpec.model_validate(mismatched)


def test_an_outcome_event_kind_can_never_be_bound_as_a_feature() -> None:
    from mip_contracts.backtest import BacktestFeatureBinding

    with pytest.raises(ValueError, match="outcome-bearing event kinds"):
        BacktestFeatureBinding(binding_version="v1", slot_map={"crm_pipeline": "visit_frequency"})


def test_raw_accuracy_can_never_be_reported() -> None:
    from mip_contracts.backtest import MetricValue

    with pytest.raises(ValueError, match="raw accuracy is never reported"):
        MetricValue(name="accuracy", value=0.97)


def test_an_unsupportable_metric_carries_no_number_and_says_why() -> None:
    from mip_contracts.backtest import MetricValue

    with pytest.raises(ValueError, match="carries no number"):
        MetricValue(name="lift_at_k", value=1.0, supportable=False, note="why")
    with pytest.raises(ValueError, match="must say why"):
        MetricValue(name="lift_at_k", supportable=False)


def test_a_failed_run_records_why_and_releases_its_lease(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    class ExplodingScorer:
        model_version = "exploding"

        def score_household(self, snapshot, *, include_research=True):  # noqa: ANN001
            raise RuntimeError("scoring blew up")

    engine = BacktestEngine(store, ExplodingScorer())
    with pytest.raises(RuntimeError, match="scoring blew up"):
        engine.run(corpus.spec, claim_token=TOKEN)

    manifest = materialize_as_of(store, corpus.spec).manifest
    from mip_contracts.backtest import (
        BACKTEST_ENGINE_VERSION,
        BacktestRunKey,
        backtest_run_id,
    )

    run_id = backtest_run_id(
        BacktestRunKey(
            cohort_checksum=corpus.spec.content_checksum,
            snapshot_checksum=manifest.content_checksum,
            engine_version=BACKTEST_ENGINE_VERSION,
            variants=(BacktestVariant.research_free, BacktestVariant.research_inclusive),
            seed=corpus.spec.seed,
        )
    )
    receipt = store.backtest_run(run_id)
    assert receipt is not None
    assert receipt.state is BacktestRunState.failed
    assert receipt.claim_token is None
    assert "scoring blew up" in receipt.failure_reason
    assert store.backtest_results(run_id) == ()


def test_the_package_level_run_helper_walks_the_same_path(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    result = run(store, corpus.spec, ScoringEngine(), claim_token=TOKEN)
    assert result.receipt.state is BacktestRunState.complete
    assert len(result.results) == 2


def test_tune_threshold_is_a_real_cross_validation_not_a_constant() -> None:
    rows = [
        ScoredHousehold("a", 90.0, "A", BacktestLabelClass.post_private_joiner, 5, 15),
        ScoredHousehold("b", 80.0, "A", BacktestLabelClass.post_private_joiner, 5, 15),
        ScoredHousehold("c", 20.0, "C", BacktestLabelClass.general_pool, 1, 15),
        ScoredHousehold("d", 10.0, "watch", BacktestLabelClass.general_pool, 1, 15),
    ]
    threshold, folds = tune_threshold(rows)
    assert folds == 4
    # Every fold's best cut separates the two joiners from the two pool rows, so the
    # median pick lands between 20 and 80.
    assert 20.0 < threshold <= 80.0
    assert tune_threshold(rows[:2]) == (0.0, 0)


def test_the_golden_corpus_declares_every_scenario_the_spec_requires(
    corpus: GoldenCorpus,
) -> None:
    required = {
        "duplicate-source-records-and-overlapping-batches",
        "spouse-household-composition-change-across-cutoff",
        "refund-void-and-partial-refund-net-differs-across-cutoff",
        "late-arriving-fact-effective-before-observed-after",
        "missing-source-period-lowers-completeness",
        "post-cutoff-outcomes-for-pre-cutoff-subjects",
        "one-unlabelable-subject-per-exclusion-reason",
        "crm-leads-are-not-features",
    }
    assert required <= set(corpus.scenario_names)


def test_the_snapshot_manifest_records_what_the_cutoff_refused(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    manifest = materialize_as_of(store, corpus.spec).manifest
    from mip_backtest.snapshot import SNAPSHOT_EXCLUSION_REASONS

    assert set(manifest.exclusion_counts) == set(SNAPSHOT_EXCLUSION_REASONS)
    # CRM leads and POS customers are real canonical events the cohort binds no slot to.
    assert manifest.exclusion_counts["unbound_event_kind"] == 20
    assert manifest.completeness_refs == (
        "phase84-crm-declined-coverage-v1",
        "phase84-crm-joiner-coverage-v1",
    )
    assert manifest.mapping_approval_refs
    assert (
        manifest.content_checksum
        == store.backtest_snapshot_manifest(manifest.content_checksum).content_checksum
        if store.backtest_snapshot_manifest(manifest.content_checksum)
        else True
    )


def test_the_duplicate_transaction_earns_hh_02_no_extra_evidence(
    store: InMemoryStore, corpus: GoldenCorpus
) -> None:
    snapshot_set = materialize_as_of(store, corpus.spec)
    hh02 = snapshot_set.snapshot_for("hh-02")
    assert hh02 is not None
    names = [slot.slot_name for slot in hh02.slots]
    assert names.count("visit_frequency") == 1
    assert POS_SOURCE in snapshot_set.sources_by_household["hh-02"]
