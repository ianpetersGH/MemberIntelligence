from __future__ import annotations

from datetime import date

from research_doubles import seeded_store, serving

from mip_contracts.config import ResearchBounds
from mip_contracts.enums import RunOutcome, TaskKind
from mip_contracts.errors import LLMUnavailable
from mip_contracts.ids import ModelRef, Money
from mip_contracts.llm import CallLogEntry, CostReport
from mip_contracts.testing import GOLDEN_MANUAL_SEED
from mip_contracts.testing.golden import HH_JORDAN
from mip_gates.bench import LiveBenchReport, LiveBenchResult
from mip_research import DeepResearchConnector, build_seed, mvp_research_config

SEED = build_seed(GOLDEN_MANUAL_SEED)


def _connector(llm, *, max_tokens: int = 60_000) -> DeepResearchConnector:
    return DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=seeded_store(),
        config=mvp_research_config(
            research=ResearchBounds(r2_max_searches=3, r2_max_tokens=max_tokens)
        ),
    )


def test_run_truncated_on_the_search_axis_records_which_axis() -> None:
    run = _connector(serving("truncated_partial", searches_used=3)).research(SEED, "2026-H2")
    assert run.outcome is RunOutcome.truncated
    assert run.truncation_axis == "search"
    assert run.truncation_mode == "truncated_at_bound"


def test_search_saturation_is_visible_in_the_bench_report() -> None:
    report = LiveBenchReport(
        results=(
            LiveBenchResult(
                household_id="hh-saturated",
                tier="gemini",
                rank=1,
                searches_used=30,
                truncation_axis="search",
            ),
        ),
        tier_names=("gemini",),
        ceiling=Money("1.00"),
        spent=Money("0.00"),
        sample_size=1,
    )
    markdown = report.to_markdown(run_date=date(2026, 8, 7))
    assert "| hh-saturated | no | 0 | 30 | search |" in markdown


class _BoundedFallbackLLM:
    def __init__(self) -> None:
        self.calls = 0
        self.log: list[CallLogEntry] = []

    def complete(self, _task, _payload, _schema, **_kwargs):
        self.calls += 1
        if self.calls > 1:
            raise AssertionError("the token bound must stop before the next call")
        self.log.append(
            CallLogEntry(
                task=TaskKind.research_r2,
                model=ModelRef("anthropic/claude-opus-5"),
                tokens_in=90,
                tokens_out=10,
                cost=Money("0.01"),
            )
        )
        raise LLMUnavailable("anthropic", "scripted outage after measured response")

    def cost_report(self) -> CostReport:
        return CostReport(calls=self.log, total_cost=Money("0.01"))


def test_token_bound_stops_the_loop_before_the_next_call() -> None:
    llm = _BoundedFallbackLLM()
    run = _connector(llm, max_tokens=100).research(SEED, "2026-H2")
    assert llm.calls == 1
    assert run.outcome is RunOutcome.truncated
    assert run.truncation_axis == "token"
    assert run.truncation_mode == "truncated_at_bound"


def test_single_call_overrun_is_recorded_distinctly_from_a_clean_stop() -> None:
    run = _connector(serving("confirmed_substantial"), max_tokens=120).research(SEED, "2026-H2")
    assert run.tokens_in + run.tokens_out > 120
    assert run.truncation_axis == "token"
    assert run.truncation_mode == "overran_bound"


def test_single_call_overrun_and_the_hard_backstop_are_explicit_in_bench_telemetry() -> None:
    report = LiveBenchReport(
        results=(
            LiveBenchResult(
                household_id="hh-overrun",
                tier="opus",
                rank=1,
                truncation_axis="token",
                truncation_mode="overran_bound",
                tokens_in=710_003,
            ),
        ),
        tier_names=("opus",),
        ceiling=Money("5.00"),
        spent=Money("0.00"),
        sample_size=1,
    )

    markdown = report.to_markdown(run_date=date(2026, 8, 8))

    assert "token/overran_bound" in markdown
    assert "post-hoc run-shape labels" in markdown
    assert "cannot interrupt a provider call" in markdown
    assert "provider account/key spend cap is the hard backstop" in markdown


def test_bench_report_splits_input_and_output_tokens() -> None:
    report = LiveBenchReport(
        results=(
            LiveBenchResult(
                household_id="hh-tokens",
                tier="opus",
                rank=1,
                tokens_in=180_000,
                tokens_out=12_000,
            ),
        ),
        tier_names=("opus",),
        ceiling=Money("1.00"),
        spent=Money("0.00"),
        sample_size=1,
    )
    markdown = report.to_markdown(run_date=date(2026, 8, 7))
    assert "Tokens in | Tokens out" in markdown
    assert "| 180000 | 12000 |" in markdown
