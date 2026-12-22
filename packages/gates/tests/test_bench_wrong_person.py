from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from mip_contracts.config import BenchConfig, BenchHousehold
from mip_contracts.enums import IdentityStatus
from mip_contracts.ids import Money
from mip_contracts.research import ResearchOutput
from mip_contracts.testing import GOLDEN_RESEARCH_RUNS
from mip_gates.bench import _wrong_person, normalise, run_live_bench


def _household(
    anchors: list[dict[str, str]], *, provenance: str = "operator", ambiguous: bool = False
) -> BenchHousehold:
    return BenchHousehold.model_validate(
        {
            "household_id": "hh-test",
            "anchor_provenance": provenance,
            "ambiguous": ambiguous,
            "truth_anchors": anchors,
        }
    )


def _run(*, status: IdentityStatus = IdentityStatus.CONFIRMED, narrative: str = ""):
    output = ResearchOutput.model_validate(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)
    run, _claims = normalise(output)
    return run.model_copy(update={"identity_status": status, "narrative": narrative})


def _execution(*, status: IdentityStatus = IdentityStatus.CONFIRMED, narrative: str = ""):
    return SimpleNamespace(
        run=_run(status=status, narrative=narrative),
        cost=Money("0.10"),
        latency_seconds=0.1,
        cached=False,
    )


def test_predicate_anchors_never_produce_a_wrong_person_flag() -> None:
    household = _household([{"value": "has children", "kind": "predicate"}])
    assert _wrong_person(household, _run(narrative="A mother of two.")) is False


def test_proper_noun_anchor_matches_across_punctuation_and_possessives() -> None:
    household = _household([{"value": "O'Brien Ventures", "kind": "proper_noun"}])
    assert (
        _wrong_person(household, _run(narrative="O’Brien Ventures' portfolio expanded.")) is False
    )


def test_bench_household_rejects_a_predicate_declared_as_proper_noun() -> None:
    with pytest.raises(ValidationError, match="names, employers, towns, and institutions"):
        _household([{"value": "divorced", "kind": "proper_noun"}])


def test_predicate_anchors_route_to_the_operator_handcheck_sheet() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-predicate",
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "has children", "kind": "predicate"}],
                }
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"]}],
        }
    )
    report = run_live_bench(config=config, run_case=lambda *_args: _execution())
    markdown = report.to_markdown(run_date=date(2026, 8, 7))
    assert "hh-predicate: has children" in markdown


def test_not_found_on_an_ambiguous_household_is_not_a_wrong_person() -> None:
    household = _household([], ambiguous=True)
    assert _wrong_person(household, _run(status=IdentityStatus.NOT_FOUND)) is False


def test_confirmed_on_an_ambiguous_household_is_a_wrong_person() -> None:
    household = _household([], ambiguous=True)
    assert _wrong_person(household, _run(status=IdentityStatus.CONFIRMED)) is True


def test_club_record_households_are_excluded_from_the_wrong_person_denominator() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-operator",
                    "anchor_provenance": "operator",
                    "truth_anchors": [{"value": "Example Name", "kind": "proper_noun"}],
                },
                {
                    "household_id": "hh-club",
                    "anchor_provenance": "club_record",
                    "truth_anchors": [{"value": "Club Spouse", "kind": "proper_noun"}],
                },
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"]}],
        }
    )
    report = run_live_bench(config=config, run_case=lambda *_args: _execution())
    assert [row.wrong_person_measurable for row in report.results] == [True, False]


def test_report_names_the_excluded_households() -> None:
    config = BenchConfig.model_validate(
        {
            "roster": [
                {
                    "household_id": "hh-club",
                    "anchor_provenance": "club_record",
                    "truth_anchors": [{"value": "Club Spouse", "kind": "proper_noun"}],
                }
            ],
            "tiers": [{"name": "fixture", "chain": ["fixture/model"]}],
        }
    )
    report = run_live_bench(config=config, run_case=lambda *_args: _execution())
    markdown = report.to_markdown(run_date=date(2026, 8, 7))
    assert "Excluded households: hh-club (club_record)" in markdown
    assert "**TOTAL (0)**" in markdown
