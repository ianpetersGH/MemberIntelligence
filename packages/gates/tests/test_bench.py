"""The bench harness, executed end to end against the recorded fixtures.

MVP step 4 AC. This is the CI half of Functional §8's "written once, used twice": the same
assertion functions the production gate calls, run over raw `12` §4 payloads with no node,
no API key and no spend. The operator's live half is
``packages/gates/bench/promptfooconfig.yaml``, which reaches these functions through
``assert_shim.py``.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from mip_contracts.config import BenchConfig
from mip_contracts.ids import Money
from mip_contracts.research import ResearchOutput
from mip_contracts.testing import ADVERSARIAL_RESEARCH_RUNS, GOLDEN_RESEARCH_RUNS
from mip_gates import assert_research_payload, run_bench
from mip_gates.bench import (
    AMBIGUOUS_FACT_ERROR,
    AmbiguousRosterFactError,
    normalise,
    recorded_bench_cases,
    run_live_bench,
)

BENCH_DIR = Path(__file__).resolve().parents[1] / "bench"


def test_the_bench_runs_end_to_end_against_the_recorded_fixtures() -> None:
    report = run_bench()
    assert len(report.results) == len(GOLDEN_RESEARCH_RUNS) + len(ADVERSARIAL_RESEARCH_RUNS)
    assert report.ok, "\n" + report.as_table()


@pytest.mark.parametrize("case", recorded_bench_cases(), ids=lambda case: case.name)
def test_each_recorded_payload_gets_the_verdict_its_fixture_declares(case: object) -> None:
    report = run_bench([case])  # type: ignore[list-item]
    result = report.results[0]
    assert result.ok, (
        f"{result.name}: expected pass={result.expect_pass} with {result.expect_codes}, "
        f"got pass={result.passed} with {result.codes}"
    )


def test_the_bench_and_the_gate_are_the_same_functions_not_a_copy() -> None:
    """Architecture E.6 / Functional §8. If this ever fails, the bench has grown its own
    assertions and the two are free to drift — which is the failure mode the shared library
    exists to make impossible."""
    import mip_gates.bench as bench_module
    from mip_gates.assertions import check_research_run

    assert bench_module.check_research_run is check_research_run


def test_bench_assertions_are_the_gate_assertions_by_import() -> None:
    import mip_gates.assertions as assertions
    import mip_gates.bench as bench_module

    assert bench_module.check_research_run is assertions.check_research_run


def _execution(
    fixture: str = "confirmed_substantial",
    *,
    cost: str = "1.00",
    mapped: bool = False,
) -> SimpleNamespace:
    output = ResearchOutput.model_validate(GOLDEN_RESEARCH_RUNS[fixture].payload)
    run, claims = normalise(output)
    if mapped and claims:
        claims[0] = claims[0].model_copy(update={"mapped_slot": "career_role"})
    run = run.model_copy(
        update={
            "claims": claims,
            "claims_mapped": 1 if mapped else 0,
            "cost": Money(cost),
        }
    )
    return SimpleNamespace(
        run=run,
        cost=Money(cost),
        modeled_cost=Money("0.90"),
        input_cost=Money("0.40"),
        output_cost=Money("0.50"),
        tool_cost=Money("0.10"),
        models_called=("fixture/model", "fixture/reviewer"),
        call_count=2,
        latency_seconds=0.25,
        cached=False,
    )


def test_bench_hard_fails_if_an_ambiguous_roster_household_writes_any_fact() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-common",
                    "ambiguous": True,
                    "anchor_provenance": "operator",
                    "rank": 1,
                }
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"], "rank": 1}],
            "ceiling_usd_total": "5.00",
        }
    )

    with pytest.raises(AmbiguousRosterFactError, match=AMBIGUOUS_FACT_ERROR):
        run_live_bench(config=config, run_case=lambda _household, _tier: _execution(mapped=True))


def test_confirmed_on_ambiguous_disqualifies_the_arm_even_before_mapping() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-common",
                    "ambiguous": True,
                    "anchor_provenance": "operator",
                }
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"]}],
            "ceiling_usd_total": "5.00",
        }
    )

    report = run_live_bench(config=config, run_case=lambda _household, _tier: _execution())

    assert report.results[0].disqualified is True
    assert "CONFIRMED | YES" in report.to_markdown(run_date=date(2026, 8, 7))


def test_bench_respects_the_total_ceiling_and_stops_ranked() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-second",
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "Example Geography", "kind": "proper_noun"}],
                    "rank": 20,
                },
                {
                    "household_id": "hh-first",
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "Example Geography", "kind": "proper_noun"}],
                    "rank": 10,
                },
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"]}],
            "ceiling_usd_total": "5.00",
        }
    )
    called: list[str] = []

    def run_case(household: object, _tier: object) -> SimpleNamespace:
        called.append(household.household_id)  # type: ignore[attr-defined]
        return _execution(cost="6.00")

    report = run_live_bench(config=config, run_case=run_case)

    assert called == ["hh-first"]
    assert report.spent == Money("6.00"), "the crossing run reports its measured overshoot"
    assert [row.household_id for row in report.results] == ["hh-first", "hh-second"]
    assert report.results[1].skipped is True
    assert "rank order" in (report.results[1].skip_reason or "")


def test_bench_stops_before_a_call_that_could_cross_the_ceiling() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-first",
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
            "reserve_usd_per_run": "2.40",
        }
    )
    called: list[str] = []

    def run_case(household: object, _tier: object) -> SimpleNamespace:
        called.append(household.household_id)  # type: ignore[attr-defined]
        return _execution(cost="3.00")

    report = run_live_bench(config=config, run_case=run_case)

    assert called == ["hh-first"]
    assert report.spent == Money("3.00"), "the measured first call remains under the ceiling"
    assert report.results[1].skipped is True
    assert report.results[1].skip_reason == (
        "total ceiling reservation reached; held in best-first rank order"
    )


def test_bench_default_reserve_matches_the_recorded_observed_peak_margin() -> None:
    assert BenchConfig().reserve_usd_per_run == Money("4.40")


def test_bench_report_contains_decision_metrics_per_tier() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-known",
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "Example Geography", "kind": "proper_noun"}],
                }
            ],
            "tiers": [
                {"name": "alpha", "chain": ["fixture/alpha"]},
                {"name": "beta", "chain": ["fixture/beta"]},
            ],
            "ceiling_usd_total": "5.00",
            "citation_sample_size": 1,
        }
    )
    report = run_live_bench(config=config, run_case=lambda _household, _tier: _execution())
    markdown = report.to_markdown(run_date=date(2026, 7, 31))

    for tier in ("alpha", "beta"):
        section = markdown.split(f"## Tier: {tier}", 1)[1].split("## Tier:", 1)[0]
        assert "### 1. Refusal rate" in section
        assert "### 2. Claim count" in section
        assert "### 3. Citation-validity sample sheet" in section
        assert "### 4. Wrong-person flags" in section
        assert "Worst-decile yield" in section
        assert "### 5. Identity + gate outcome" in section
        assert "### 6. Reconciled cost + latency" in section
    assert "## Cross-arm identity stability" in markdown
    assert "Recommendation:" in markdown


def test_live_bench_projects_household_wrong_person_hold_and_spend_from_named_profile_rows() -> (
    None
):
    """A household line cannot average away a mis-anchored second adult."""

    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-profiled",
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "Example Geography", "kind": "proper_noun"}],
                }
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"]}],
            "ceiling_usd_total": "10.00",
        }
    )
    execution = _execution(cost="9.99")
    execution.profile_metrics = SimpleNamespace(
        profiles=(
            SimpleNamespace(
                profile_id="profile-alice",
                person_id="alice",
                marginal_spend=Money("1.20"),
                identity_hold=False,
                wrong_person=False,
            ),
            SimpleNamespace(
                profile_id="profile-bob",
                person_id="bob",
                marginal_spend=Money("2.30"),
                identity_hold=True,
                wrong_person=True,
            ),
        )
    )

    report = run_live_bench(config=config, run_case=lambda _household, _tier: execution)
    result = report.results[0]

    assert report.spent == Money("3.50")
    assert result.cost == Money("3.50")
    assert result.wrong_person is True
    assert result.wrong_person_measurable is True
    assert result.household_identity_hold_count == 1
    assert [row.person_id for row in result.profile_metrics] == ["alice", "bob"]
    markdown = report.to_markdown(run_date=date(2026, 8, 14))
    assert "### 4a. Per-profile identity, hold, and spend" in markdown
    assert "| hh-profiled | alice | clear | clear | $1.2000 |" in markdown
    assert "| hh-profiled | bob | WRONG | HOLD | $2.3000 |" in markdown


def test_the_bench_passes_a_linkedin_url_in_raw_payload_form() -> None:
    """#465 (2026-08-29): The bench passes a LinkedIn source URL when other rails pass."""
    payload = {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name+geography"],
        "claims": [
            {
                "category": "career",
                "state": "CONFIRMED",
                "claim": "Head of engineering at a New York software company.",
                "source_url": "https://www.linkedin.com/in/example-person",
                "source_date": "2025-03-04",
                "confidence": "high",
                "anchors": ["name+geography", "name+employer"],
            }
        ],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }
    assert assert_research_payload(payload) == []


def test_a_claim_dict_with_no_date_key_is_caught_before_typing_erases_it() -> None:
    """F3.18 — the missing *field* case cannot survive normalisation into a
    ``ResearchClaim`` (whose validator forbids it), so the raw dict is where it is
    checked. An explicit "undated" travels the normal path and passes."""
    base = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload
    broken = json.loads(json.dumps(base))
    broken["claims"][0].pop("source_date")

    assert [reason.code for reason in assert_research_payload(broken)] == [
        "claim_missing_date_field"
    ]
    assert assert_research_payload(base) == []


def test_the_undated_golden_claim_passes_the_bench_at_capped_confidence() -> None:
    payload = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload
    assert any(claim["source_date"] == "undated" for claim in payload["claims"])
    assert assert_research_payload(payload) == []


# --------------------------------------------------------------------------------------
# The promptfoo wiring (the operator's live bench)
# --------------------------------------------------------------------------------------


def test_the_promptfoo_config_exists_and_points_at_the_shared_shim() -> None:
    config = (BENCH_DIR / "promptfooconfig.yaml").read_text()
    assert "file://assert_shim.py" in config
    # The `12` §4 JSON Schema is referenced in contracts, never copied into the bench dir.
    assert "contracts/src/mip_contracts/schemas/research_output.schema.json" in config
    assert not list(BENCH_DIR.glob("*.schema.json"))


def test_the_assert_shim_grades_through_the_production_assertions() -> None:
    """The shim is loaded the way promptfoo loads it — by path, not by package import."""
    spec = importlib.util.spec_from_file_location("assert_shim", BENCH_DIR / "assert_shim.py")
    assert spec is not None and spec.loader is not None
    shim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shim)

    clean = shim.get_assert(json.dumps(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload))
    assert clean["pass"] is True

    linkedin_payload = {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name+geography"],
        "claims": [
            {
                "category": "career",
                "state": "CONFIRMED",
                "claim": "Head of engineering at a New York software company.",
                "source_url": "https://www.linkedin.com/in/example-person",
                "source_date": "2025-03-04",
                "confidence": "high",
                "anchors": ["name+geography", "name+employer"],
            }
        ],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }
    linkedin_res = shim.get_assert(json.dumps(linkedin_payload))
    assert linkedin_res["pass"] is True

    missing_url = ADVERSARIAL_RESEARCH_RUNS["reject_missing_source_url"].payload
    bad = shim.get_assert(json.dumps(missing_url))
    assert bad["pass"] is False
    assert "claim_missing_source_url" in bad["reason"]

    assert shim.get_assert("I'm sorry, I can't help with that.")["pass"] is False
