"""Phase 7.2 outage-vs-refusal exhaustion cache policy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from research_doubles import ChainLLM, golden_payload, outage, refusal

from mip_contracts.enums import CallSite, RunOutcome
from mip_contracts.errors import LLMSchemaError
from mip_contracts.ids import RunId
from mip_contracts.testing import GOLDEN_MANUAL_SEED, GOLDEN_RESEARCH_RUNS
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import DeepResearchConnector, build_seed, mvp_research_config

SEED = build_seed(GOLDEN_MANUAL_SEED)
WINDOW = "2026-H2"


class FrozenClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 8, 4, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def _connector(
    store, llm, clock: FrozenClock, *, outage_recheck_hours: int = 24
) -> DeepResearchConnector:
    return DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=mvp_research_config(research={"outage_recheck_hours": outage_recheck_hours}),
        call_site=CallSite.R2,
        clock=clock,
    )


def test_all_refused_exhaustion_is_cached_for_the_full_window(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM([refusal("tier-1"), refusal("tier-2")])
    connector = _connector(store, llm, clock, outage_recheck_hours=2)

    first = connector.research(SEED, WINDOW)
    clock.advance(days=120)
    second = connector.research(SEED, WINDOW)

    assert first.outcome is RunOutcome.exhausted
    assert first.exhaustion_cause == "refused"
    assert second.run_id == first.run_id
    assert llm.attempts == 2, "the second call makes zero provider attempts"


def test_outage_exhaustion_reattempts_after_the_recheck_window(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM([outage("tier-1"), outage("tier-2"), golden_payload("confirmed_substantial")])
    connector = _connector(store, llm, clock, outage_recheck_hours=2)

    exhausted = connector.research(SEED, WINDOW)
    clock.advance(hours=2, seconds=1)
    retried = connector.research(SEED, WINDOW)

    assert exhausted.exhaustion_cause == "unavailable"
    assert retried.run_id != exhausted.run_id
    assert retried.outcome is RunOutcome.completed
    assert llm.attempts == 3
    assert len(store.research_runs) == 2, "the exhausted audit row is retained"
    assert store.lookup(connector.cache_key_for(WINDOW)) == retried


def test_outage_exhaustion_within_the_window_does_not_retry(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM([outage("tier-1"), outage("tier-2")])
    connector = _connector(store, llm, clock, outage_recheck_hours=2)

    first = connector.research(SEED, WINDOW)
    clock.advance(hours=1, minutes=59)
    second = connector.research(SEED, WINDOW)

    assert first.exhaustion_cause == "unavailable"
    assert second.run_id == first.run_id
    assert llm.attempts == 2


def test_legacy_rows_without_cause_behave_as_refused(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM([])
    connector = _connector(store, llm, clock)
    legacy = GOLDEN_RESEARCH_RUNS["refused_policy"].record.model_copy(
        update={
            "run_id": RunId("run-legacy-exhausted"),
            "household_id": HH_JORDAN,
            "outcome": RunOutcome.exhausted,
            "cache_key": connector.cache_key_for(WINDOW),
            "completed_at": clock(),
        }
    )
    store.persist(legacy)

    clock.advance(days=120)
    cached = connector.research(SEED, WINDOW)

    assert cached.exhaustion_cause is None
    assert cached.run_id == legacy.run_id
    assert llm.attempts == 0


def test_mixed_refusal_and_outage_is_classified_mixed(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM([refusal("tier-1"), outage("tier-2")])

    run = _connector(store, llm, clock).research(SEED, WINDOW)

    assert run.exhaustion_cause == "mixed"


def test_schema_exhaustion_is_classified_unavailable(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM(
        [
            LLMSchemaError(2, "tier-1 malformed output"),
            LLMSchemaError(2, "tier-2 malformed output"),
        ]
    )

    run = _connector(store, llm, clock).research(SEED, WINDOW)

    assert run.exhaustion_cause == "unavailable"
