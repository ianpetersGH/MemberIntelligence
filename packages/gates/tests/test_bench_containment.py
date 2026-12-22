from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from mip_contracts.config import BenchConfig
from mip_contracts.errors import LLMUnavailable
from mip_contracts.ids import Money
from mip_contracts.research import ResearchOutput
from mip_contracts.testing import GOLDEN_RESEARCH_RUNS
from mip_gates.bench import AmbiguousRosterFactError, normalise, run_live_bench


def _config(*, ambiguous: bool = False) -> BenchConfig:
    return BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-first",
                    "ambiguous": ambiguous,
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "Example Geography", "kind": "proper_noun"}],
                    "rank": 1,
                },
                {
                    "household_id": "hh-second",
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "Example Geography", "kind": "proper_noun"}],
                    "rank": 2,
                },
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"]}],
            "ceiling_usd_total": "5.00",
        }
    )


def _execution(*, mapped: bool = False) -> SimpleNamespace:
    payload = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload
    run, claims = normalise(ResearchOutput.model_validate(payload))
    if mapped:
        claims[0] = claims[0].model_copy(update={"mapped_slot": "career_role"})
    run = run.model_copy(
        update={"claims": claims, "claims_mapped": int(mapped), "cost": Money("0.10")}
    )
    return SimpleNamespace(run=run, cost=Money("0.10"), latency_seconds=0.1, cached=False)


def test_transport_failure_on_one_cell_does_not_abort_the_matrix() -> None:
    called: list[str] = []

    def run_case(household: object, _tier: object) -> SimpleNamespace:
        household_id = household.household_id  # type: ignore[attr-defined]
        called.append(household_id)
        if household_id == "hh-first":
            raise LLMUnavailable("fixture", "connection reset")
        return _execution()

    report = run_live_bench(config=_config(), run_case=run_case)

    assert called == ["hh-first", "hh-second"]
    assert len(report.failed) == 1
    assert report.failed[0].failure_type == "LLMUnavailable"
    assert report.results[1].failed is False


def test_ambiguous_roster_fact_error_still_aborts_the_matrix() -> None:
    with pytest.raises(AmbiguousRosterFactError):
        run_live_bench(
            config=_config(ambiguous=True),
            run_case=lambda _household, _tier: _execution(mapped=True),
        )


def test_report_marks_a_matrix_with_failed_cells_as_incomplete() -> None:
    report = run_live_bench(
        config=_config(),
        run_case=lambda _household, _tier: (_ for _ in ()).throw(
            LLMUnavailable("fixture", "connection reset")
        ),
    )

    markdown = report.to_markdown(run_date=date(2026, 8, 7))

    assert "Matrix status: INCOMPLETE — 2 failed cell(s)" in markdown
    assert "## Failed cells — matrix incomplete" in markdown
    assert "LLMUnavailable" in markdown
    assert "Recommendation: none; matrix is incomplete" in markdown
