"""#596/#618 C17 cohort order: exact intervals reach the production digest rank path."""

from __future__ import annotations

import ast
import itertools
from pathlib import Path

import pytest
from pydantic import ValidationError

from mip_assembler import CAPACITY_COHORT_ORDER_VERSION, order_capacity_cohort, select
from mip_contracts.digest import CapacityBandEvidence, DigestInputs, ScoredRecordView
from mip_contracts.domain import ScoreRow
from mip_contracts.enums import Quadrant, Tier
from mip_contracts.ids import HouseholdId
from mip_contracts.ingest import DateRange


def _band(
    reference: str, low: int | None, high: int | None, currency: str | None = "USD"
) -> CapacityBandEvidence:
    return CapacityBandEvidence(
        measurement_ref=reference,
        band_low_minor_units=low,
        band_high_minor_units=high,
        currency=currency,
    )


def _view(name: str, fit: float, *bands: CapacityBandEvidence) -> ScoredRecordView:
    household = HouseholdId(f"hh-{name}")
    return ScoredRecordView(
        household=household,
        label=name,
        score=ScoreRow(
            household_id=household,
            fit=fit,
            evidence_strength=fit,
            completeness=1.0,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="scoring-sixdim-1.0.0",
        ),
        capacity_bands=bands,
    )


def _baseline(view: ScoredRecordView) -> tuple[object, ...]:
    return (view.score.fit, str(view.household))


def _score_cohort(view: ScoredRecordView) -> tuple[object, ...]:
    return (view.score.fit,)


def test_overlap_chain_is_transitive_and_permutation_stable() -> None:
    # Pairwise overlap-as-tie would say A~B and B~C while A<C.  The cohort DAG says only
    # what is proved (C before A) and uses the pre-existing baseline between incomparable rows.
    a = _view("a", 10.0, _band("a", 0, 10))
    b = _view("b", 10.0, _band("b", 5, 15))
    c = _view("c", 10.0, _band("c", 11, 20))

    orders = {
        tuple(
            row.label
            for row in order_capacity_cohort(
                rows,
                baseline_key=_baseline,
                score_cohort_key=_score_cohort,
            )
        )
        for rows in itertools.permutations((a, b, c))
    }

    assert orders == {("c", "b", "a")}
    assert CAPACITY_COHORT_ORDER_VERSION == "c17-cohort-interval-order-v1"


def test_incomplete_and_cross_currency_rows_keep_the_existing_digest_order() -> None:
    first = _view("z-first", 10.0, _band("first", 1, None))
    second = _view("y-second", 10.0, _band("second", 100, 200, "EUR"))
    third = _view("x-third", 10.0, _band("third", 1, 2, "USD"))

    assert [
        row.label
        for row in order_capacity_cohort(
            (third, second, first),
            baseline_key=_baseline,
            score_cohort_key=_score_cohort,
        )
    ] == ["z-first", "y-second", "x-third"]


def test_capacity_never_outweighs_a_fixed_s15_score_axis() -> None:
    stronger_score = _view("stronger-score", 60.0, _band("lower-band", 1, 2))
    weaker_score = _view("weaker-score", 50.0, _band("higher-band", 100, 200))

    assert [
        row.label
        for row in order_capacity_cohort(
            (weaker_score, stronger_score),
            baseline_key=_baseline,
            score_cohort_key=_score_cohort,
        )
    ] == ["stronger-score", "weaker-score"]


def test_household_max_interval_uses_exact_bounds_without_summing_or_midpoint() -> None:
    household_max = _view(
        "a-household-max",
        10.0,
        _band("person-a", 0, 10),
        _band("person-b", 100, 110),
    )
    other = _view("z-other", 10.0, _band("other", 50, 90))

    ordered = order_capacity_cohort(
        (other, household_max),
        baseline_key=_baseline,
        score_cohort_key=_score_cohort,
    )
    assert [row.label for row in ordered] == ["a-household-max", "z-other"]
    assert household_max.capacity_bands[1].band_low_minor_units == 100

    with pytest.raises(ValidationError, match="valid integer"):
        _band("rounded", 10.5, 20)  # type: ignore[arg-type]


def test_select_rank_change_and_ablation_reach_the_real_digest_path() -> None:
    lower = _view("z-lower", 50.0, _band("lower", 100, 200))
    higher = _view("a-higher", 50.0, _band("higher", 300, 400))
    inputs = DigestInputs(
        period=DateRange.model_validate({"start": "2026-09-01", "end": "2026-09-07"}),
        rated_leads=[lower, higher],
    )

    ranked = select(inputs)
    assert [row.label for row in ranked.rated_leads] == ["a-higher", "z-lower"]

    ablated = inputs.model_copy(
        update={
            "rated_leads": [
                row.model_copy(update={"capacity_bands": ()}) for row in inputs.rated_leads
            ]
        }
    )
    assert [row.label for row in select(ablated).rated_leads] == ["z-lower", "a-higher"]


def test_capacity_order_has_no_normalization_or_midpoint_arithmetic() -> None:
    path = Path(__file__).parents[1] / "src" / "mip_assembler" / "capacity_order.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    assert not any(isinstance(node, (ast.Div, ast.Mult)) for node in ast.walk(tree))
