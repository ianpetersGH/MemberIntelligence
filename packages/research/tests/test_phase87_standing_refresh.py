"""Phase 8.7 §6 / ADR-0017 — the standing re-sweep research refresh window (issue #102).

The bug this closes is quiet rather than loud: the standing R1/R2 path passed the literal
``"current"`` as its TTL window, and ``"current"`` never expires. A household researched
once was, in practice, never researched again — while the recorded policy has always been a
180-day sweep. The window is now a real duration, it rides in the cache key so the cadence
is auditable, and the prompt-version and routing-chain dimensions still invalidate on their
own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from research_doubles import ChainLLM, golden_payload

from mip_contracts.config import AppConfig
from mip_contracts.enums import CallSite
from mip_contracts.research import (
    STANDING_REFRESH_WINDOW_PREFIX,
    standing_refresh_days,
    standing_refresh_window,
)
from mip_contracts.testing import GOLDEN_MANUAL_SEED, GOLDEN_R1_RUNS
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import DeepResearchConnector, build_seed, mvp_research_config

SEED = build_seed(GOLDEN_MANUAL_SEED)
REFRESH_DAYS = 180
WINDOW = standing_refresh_window(REFRESH_DAYS)


class FrozenClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def _connector(
    store,
    llm,
    clock: FrozenClock,
    *,
    call_site: CallSite = CallSite.R2,
    **research,
) -> DeepResearchConnector:
    return DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=mvp_research_config(research={"refresh_days": REFRESH_DAYS, **research}),
        call_site=call_site,
        clock=clock,
    )


def test_the_window_token_is_readable_in_both_directions() -> None:
    assert f"{STANDING_REFRESH_WINDOW_PREFIX}-180d" == WINDOW
    assert standing_refresh_days(WINDOW) == 180
    # Windows that mean something else are left exactly as they were.
    assert standing_refresh_days("current") is None
    assert standing_refresh_days("r4-2026-01-01") is None
    assert standing_refresh_days("replicate-6f1e") is None
    assert standing_refresh_days("2026-H2") is None
    with pytest.raises(ValueError):
        standing_refresh_window(0)


@pytest.mark.parametrize(
    ("days_later", "expect_fresh_call"),
    [
        (0, False),
        # This is the actual standing-cadence interval. Both R1 and R2 deliberately
        # reuse at day 60 under ADR-0017's longer 180-day research refresh policy.
        (60, False),
        (179, False),
        # Exactly at the boundary the window has elapsed, so the next sweep pays. Stating
        # the half-open convention in a test is the point: "younger than the window reuses"
        # means age < window, and 180 days old is not younger than 180 days.
        (180, True),
        (181, True),
    ],
)
@pytest.mark.parametrize("call_site", [CallSite.R1, CallSite.R2])
def test_standing_resweep_cache_behavior_matches_the_recorded_policy(
    store, days_later: int, expect_fresh_call: bool, call_site: CallSite
) -> None:
    clock = FrozenClock()
    payload = (
        GOLDEN_R1_RUNS["r1_substantial"].payload
        if call_site is CallSite.R1
        else golden_payload("confirmed_substantial")
    )
    llm = ChainLLM([payload, payload])
    connector = _connector(store, llm, clock, call_site=call_site)

    first = connector.research(SEED, WINDOW)
    assert connector.last_cache_hit is False
    attempts_after_first = llm.attempts

    clock.advance(days=days_later)
    second = connector.research(SEED, WINDOW)

    if expect_fresh_call:
        assert connector.last_cache_hit is False
        assert second.run_id != first.run_id
        assert llm.attempts > attempts_after_first
    else:
        assert connector.last_cache_hit is True, "a run inside its window costs nothing"
        assert second.run_id == first.run_id
        assert llm.attempts == attempts_after_first


def test_the_effective_window_is_observable_on_the_run_evidence(store) -> None:
    clock = FrozenClock()
    connector = _connector(store, ChainLLM([golden_payload("confirmed_substantial")]), clock)
    run = connector.research(SEED, WINDOW)
    # The cadence is auditable from the persisted run alone, with no config to consult.
    assert run.cache_key.endswith(f"|{WINDOW}")
    assert standing_refresh_days(run.cache_key.rsplit("|", 1)[-1]) == REFRESH_DAYS


def test_a_policy_change_invalidates_exactly_the_window_it_replaced(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM(
        [golden_payload("confirmed_substantial"), golden_payload("confirmed_substantial")]
    )
    connector = _connector(store, llm, clock)
    first = connector.research(SEED, WINDOW)

    # The operator shortens the sweep. That is a different window, so the next standing run
    # is fresh — and the old row is still persisted under its own key.
    ninety = standing_refresh_window(90)
    second = connector.research(SEED, ninety)
    assert second.run_id != first.run_id
    assert store.lookup(first.cache_key) is not None


def test_prompt_or_route_change_invalidates_cache_independently_of_refresh_age(store) -> None:
    clock = FrozenClock()
    llm = ChainLLM([golden_payload("confirmed_substantial")] * 3)
    first = _connector(store, llm, clock).research(SEED, WINDOW)

    # One day old — comfortably inside a 180-day window — but a different prompt version
    # is a different question, so it re-researches anyway.
    clock.advance(days=1)
    bumped = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=mvp_research_config(research={"refresh_days": REFRESH_DAYS}),
        call_site=CallSite.R2,
        clock=clock,
        prompt_version="12-v1.3",
    )
    prompt_run = bumped.research(SEED, WINDOW)
    assert bumped.last_cache_hit is False
    assert prompt_run.run_id != first.run_id

    # And a routing-chain change does the same, on its own dimension.
    config = mvp_research_config(research={"refresh_days": REFRESH_DAYS})
    rerouted = _rerouted_connector(store, llm, clock, config)
    route_run = rerouted.research(SEED, WINDOW)
    assert rerouted.last_cache_hit is False
    assert route_run.run_id not in {first.run_id, prompt_run.run_id}


def _rerouted_connector(store, llm, clock, config: AppConfig) -> DeepResearchConnector:
    connector = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=config,
        call_site=CallSite.R2,
        clock=clock,
    )
    # A different chain is a different cache dimension; the connector exposes it as
    # ``chain_id`` and the key is built from it.
    connector.chain_id = "chain-phase87-alternate"
    return connector


def test_the_standing_stage_default_is_the_configured_window_not_a_literal() -> None:
    """The stage path no longer defaults to ``"current"`` (ADR-0017 §1)."""
    from mip_research.stages import _ttl_window

    class _Ctx:
        class config:
            settings: dict = {}

    config = AppConfig()
    assert _ttl_window(_Ctx(), config) == standing_refresh_window(config.research.refresh_days)

    # An explicit window from the composition root still wins.
    class _Explicit:
        class config:
            settings = {"ttl_window": "replicate-abc"}

    assert _ttl_window(_Explicit(), config) == "replicate-abc"
