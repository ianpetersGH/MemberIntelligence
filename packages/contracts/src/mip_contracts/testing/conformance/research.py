# ruff: noqa: F401, F403, F405, F811
"""Research conformance checks for the split store surface."""

from __future__ import annotations

from mip_contracts.enums import TaskKind
from mip_contracts.ids import ClaimId, ModelRef
from mip_contracts.llm import CallLogEntry

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_every_research_run_persists(factory: StoreFactory) -> None:
    """Refusals and ambiguities are completeness information and prompt-tuning signal, not
    failures to discard (Tech §3). All five golden outcomes round-trip."""
    store, _ = _seeded(factory)
    for name in (
        "confirmed_substantial",
        "ambiguous_common_name",
        "not_found_private",
        "truncated_partial",
        "refused_policy",
    ):
        run = GOLDEN_RESEARCH_RUNS[name].record
        assert store.persist(run) == run.run_id
        assert store.lookup(run.cache_key) is not None, "cache lookup precedes any call (F3.15)"


def check_household_research_run_history_is_complete(factory: StoreFactory) -> None:
    """The exhaustive read includes an older all-quarantined run, not only the latest."""
    store, household = _seeded(factory)
    base = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    older = base.model_copy(
        update={
            "run_id": RunId("run-history-older"),
            "household_id": household,
            "cache_key": "history-older",
            "claims": [
                claim.model_copy(
                    update={
                        "claim_id": ClaimId(f"claim-history-older-{index}"),
                        "run_id": RunId("run-history-older"),
                        "mapped_slot": None,
                        "quarantine_reason": "named_slot_semantic_mismatch",
                    }
                )
                for index, claim in enumerate(base.claims)
            ],
        }
    )
    newer = base.model_copy(
        update={
            "run_id": RunId("run-history-newer"),
            "household_id": household,
            "cache_key": "history-newer",
            "claims": [
                claim.model_copy(
                    update={
                        "claim_id": ClaimId(f"claim-history-newer-{index}"),
                        "run_id": RunId("run-history-newer"),
                    }
                )
                for index, claim in enumerate(base.claims)
            ],
        }
    )
    store.persist(newer)
    store.persist(older)

    observed = store.research_runs_for_household(household)
    assert tuple(run.run_id for run in observed) == (newer.run_id, older.run_id)
    assert observed[1].claims[0].quarantine_reason == "named_slot_semantic_mismatch"
    assert store.research_runs_for_household(HouseholdId("hh-no-history")) == ()


def check_research_exhaustion_cause_round_trips(factory: StoreFactory) -> None:
    """Phase 7.2's cache-policy field and transient-key retirement agree in both stores."""
    store, _ = _seeded(factory)
    base = GOLDEN_RESEARCH_RUNS["refused_policy"].record
    transient = base.model_copy(
        update={
            "run_id": RunId("run-transient-exhaustion"),
            "outcome": RunOutcome.exhausted,
            "exhaustion_cause": "mixed",
            "cache_key": "conformance-transient-cache-key",
        }
    )
    store.persist(transient)
    observed = store.lookup(transient.cache_key)
    assert observed is not None and observed.exhaustion_cause == "mixed"

    retired = transient.model_copy(
        update={"cache_key": f"{transient.cache_key}|transient-exhaustion:{transient.run_id}"}
    )
    store.persist(retired)
    assert store.lookup(transient.cache_key) is None
    assert store.lookup(retired.cache_key) == retired

    legacy = base.model_copy(
        update={
            "run_id": RunId("run-legacy-exhaustion"),
            "outcome": RunOutcome.exhausted,
            "exhaustion_cause": None,
            "cache_key": "conformance-legacy-cache-key",
        }
    )
    store.persist(legacy)
    legacy_observed = store.lookup(legacy.cache_key)
    assert legacy_observed is not None and legacy_observed.exhaustion_cause is None


def check_structured_research_reasons_round_trip(factory: StoreFactory) -> None:
    """Issue #174: both stores retain the gate's actionable attribution fields."""
    store, _ = _seeded(factory)
    base = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    claim_id = base.claims[0].claim_id
    rejected = base.model_copy(
        update={
            "cache_key": "conformance-structured-rejection",
            "review_reasons": [
                {
                    "code": "narrative_assertion_unbacked",
                    "detail": "adversarial reviewer: claim 0 does not support the narrative",
                    "claim_id": claim_id,
                    "sentence_idx": 2,
                }
            ],
        }
    )
    store.persist(rejected)
    observed = store.lookup(rejected.cache_key)
    assert observed is not None
    assert [reason.model_dump() for reason in observed.review_reasons] == [
        {
            "code": "narrative_assertion_unbacked",
            "detail": "adversarial reviewer: claim 0 does not support the narrative",
            "claim_id": claim_id,
            "sentence_idx": 2,
        }
    ]


def check_cache_key_is_unique(factory: StoreFactory) -> None:
    """F3.15: the same input inside the window returns the cached row rather than re-rolling."""
    store, _ = _seeded(factory)
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    store.persist(run)
    with raises(CacheKeyConflict):
        store.persist(run.model_copy(update={"run_id": RunId("run-clash")}))


__all__ = [
    "check_every_research_run_persists",
    "check_household_research_run_history_is_complete",
    "check_research_exhaustion_cause_round_trips",
    "check_structured_research_reasons_round_trip",
    "check_cache_key_is_unique",
]


def check_call_log_attribution_never_crosses_populations(factory: StoreFactory) -> None:
    """The attributed read (#597 S3) buckets a row by the column it actually carries.

    Three rows, one per attribution shape: a research-only row, a render-only row, and a
    row a run stamped before its record landed. Asking for the runs must not return the
    render's row and asking for the renders must not return a run's, because a render
    review is not something a research run bought. The empty question returns nothing
    rather than the whole log, and every ``cost_source`` survives the round trip verbatim
    — a bucket that collapsed would make a subscription-included call read as billed.
    """
    store, household = _seeded(factory)
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={
            "run_id": RunId("run-call-log-attribution"),
            "household_id": household,
            "cache_key": "call-log-attribution",
            "claims": [
                claim.model_copy(
                    update={
                        "claim_id": ClaimId(f"claim-call-log-attribution-{index}"),
                        "run_id": RunId("run-call-log-attribution"),
                    }
                )
                for index, claim in enumerate(
                    GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.claims
                )
            ],
        }
    )
    store.persist(run)
    render_id = store.create_draft(
        RenderDoc(kind=RenderKind.dossier, household=household, title="Attribution")
    )
    store.transition(render_id, RenderStatus.review_pending, "assembler")

    at = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
    store.record_call(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=ModelRef("conformance/model"),
            cost_source="configured_pricing",
            duration_ms=120,
            searches_used=3,
            tokens_in=100,
            tokens_out=10,
            at=at,
            research_run_id=run.run_id,
        )
    )
    store.record_call(
        CallLogEntry(
            task=TaskKind.render_review,
            model=ModelRef("conformance/model"),
            cost_source="subscription_included",
            duration_ms=45,
            at=at + timedelta(seconds=1),
            render_id=render_id,
        )
    )
    store.record_call(
        CallLogEntry(
            task=TaskKind.research_r1,
            model=ModelRef("conformance/model"),
            cost_source="provider_reported",
            duration_ms=7,
            at=at + timedelta(seconds=2),
            research_run_id=RunId("run-never-persisted"),
        )
    )

    assert store.call_log_rows_for() == (), "the empty question is never the whole log"

    by_run = store.call_log_rows_for(research_run_ids=[run.run_id])
    assert [row.task for row in by_run] == [TaskKind.research_r2], (
        "a render-attributed row was never bought by a research run"
    )

    by_render = store.call_log_rows_for(render_ids=[render_id])
    assert [row.task for row in by_render] == [TaskKind.render_review]
    assert by_render[0].research_run_id is None
    assert by_render[0].cost_source == "subscription_included"

    # A correlation id whose run record never landed is still real spend.
    orphan = store.call_log_rows_for(research_run_ids=[RunId("run-never-persisted")])
    assert [row.cost_source for row in orphan] == ["provider_reported"]

    both = store.call_log_rows_for(
        research_run_ids=[run.run_id, RunId("run-never-persisted")], render_ids=[render_id]
    )
    assert [row.duration_ms for row in both] == [120, 45, 7], "rows come back in write order"
    assert sorted(row.cost_source for row in both) == [
        "configured_pricing",
        "provider_reported",
        "subscription_included",
    ]
