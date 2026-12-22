from __future__ import annotations

import pytest
from pydantic import ValidationError

from mip_contracts.route_comparison import PairedReplayCohort, RouteArm
from mip_orchestrator.route_comparison import ReplayCorpus, compute_metrics, source_origin

COHORT_REF = "0" * 64


def _cells() -> list[dict[str, object]]:
    return [
        {"profile_id": profile, "arm": arm.value, "replayed": True, "standard_version": "v1"}
        for profile in ("p1", "p2")
        for arm in (
            RouteArm.A_direct_only,
            RouteArm.B_parallel_base_x2,
            RouteArm.F_combined_union,
        )
    ]


def _corpus() -> ReplayCorpus:
    return ReplayCorpus.model_validate(
        {
            "cohort": {
                "cohort_ref": COHORT_REF,
                "cells": _cells(),
                "strata_by_profile": {"p1": "confirmed", "p2": "ambiguous"},
            },
            "claims": [
                {
                    "profile_id": "p1",
                    "arm": "A_direct_only",
                    "stratum": "confirmed",
                    "claim_key": "a",
                    "category": "career",
                    "value": "Founder",
                    "citation_url": "https://www.example.com/a",
                    "identity_confirmed": True,
                    "adjudication_verdict": "supported",
                    "citation_tier3_passed": True,
                    "useful": True,
                },
                {
                    "profile_id": "p1",
                    "arm": "B_parallel_base_x2",
                    "stratum": "confirmed",
                    "claim_key": "b",
                    "category": "career",
                    "value": "Founder",
                    "citation_url": "https://example.com/b",
                    "identity_confirmed": True,
                    "adjudication_verdict": "supported",
                    "citation_tier3_passed": True,
                    "useful": True,
                    "redactions": [
                        {
                            "rule": "email",
                            "location": "excerpt",
                            "count": 2,
                            "digest": "0123456789abcdef",
                            "disposition": "retain",
                        }
                    ],
                },
                {
                    "profile_id": "p1",
                    "arm": "F_combined_union",
                    "stratum": "confirmed",
                    "claim_key": "c",
                    "category": "career",
                    "value": "Founder",
                    "citation_url": "https://example.com/b",
                    "identity_confirmed": True,
                    "adjudication_verdict": "supported",
                    "citation_tier3_passed": True,
                    "useful": True,
                },
                {
                    "profile_id": "p2",
                    "arm": "A_direct_only",
                    "stratum": "ambiguous",
                    "claim_key": "unconfirmed",
                    "category": "career",
                    "value": "Must not count",
                    "citation_url": "https://example.com/unconfirmed",
                    "identity_confirmed": False,
                    "adjudication_verdict": "supported",
                    "citation_tier3_passed": True,
                    "useful": True,
                },
            ],
            "identities": [
                {
                    "profile_id": "p2",
                    "arm": "A_direct_only",
                    "stratum": "ambiguous",
                    "baseline_status": "AMBIGUOUS",
                    "decision": "CONFIRMED",
                    "anchors": [
                        {
                            "anchor_id": "1",
                            "anchor_class": "municipality",
                            "source_url": "https://one.example/a",
                        },
                        {
                            "anchor_id": "2",
                            "anchor_class": "occupation_hint",
                            "source_url": "https://two.example/b",
                        },
                    ],
                }
            ],
            "calls": [
                {
                    "profile_id": "p1",
                    "arm": "B_parallel_base_x2",
                    "stratum": "confirmed",
                    "recorded_cost": 1.25,
                    "modeled_cost": 1.5,
                    "cost_basis": "recorded_parallel_usage",
                    "duration_ms": 100,
                }
            ],
        }
    )


def test_paired_cohort_requires_the_same_route_arms_for_each_profile() -> None:
    cells = _cells()
    cells.pop()
    with pytest.raises(ValidationError, match="same route arms"):
        PairedReplayCohort(
            cohort_ref=COHORT_REF,
            cells=cells,
            strata_by_profile={"p1": "confirmed", "p2": "ambiguous"},
        )


def test_two_routes_citing_one_page_count_one_fact() -> None:
    metrics = {metric.arm: metric for metric in compute_metrics(_corpus())}
    combined = next(
        stratum
        for stratum in metrics[RouteArm.F_combined_union].strata
        if stratum.stratum == "confirmed"
    )
    assert combined.cross_route_duplicate_share is not None
    assert combined.cross_route_duplicate_share.numerator == 1
    assert combined.correctly_accepted_unique_useful_facts.value == 1
    assert combined.correctly_accepted_unique_useful_facts.denominator_name == "profiles_in_stratum"


def test_admission_contract_is_the_only_useful_fact_gate() -> None:
    metrics = {metric.arm: metric for metric in compute_metrics(_corpus())}
    direct = metrics[RouteArm.A_direct_only]
    ambiguous = next(stratum for stratum in direct.strata if stratum.stratum == "ambiguous")
    assert ambiguous.correctly_accepted_unique_useful_facts.value == 0


def test_rescue_needs_distinct_anchor_classes_and_origins() -> None:
    direct = next(
        metric for metric in compute_metrics(_corpus()) if metric.arm is RouteArm.A_direct_only
    )
    ambiguous = next(stratum for stratum in direct.strata if stratum.stratum == "ambiguous")
    assert ambiguous.identity_rescue_with_proof.value == 1
    assert ambiguous.identity_rescue_with_proof.denominator_name == (
        "baseline_ambiguous_or_not_found_profiles"
    )


def test_metrics_keep_redactions_by_617_disposition() -> None:
    metrics = {metric.arm: metric for metric in compute_metrics(_corpus())}
    retrieval = next(
        stratum
        for stratum in metrics[RouteArm.B_parallel_base_x2].strata
        if stratum.stratum == "confirmed"
    )
    assert [
        (row.disposition.value, row.count.value, row.count.denominator_name)
        for row in retrieval.redactions
    ] == [("retain", 2, "admission_decisions")]


def test_missing_call_rows_are_unsupportable_not_zero_latency() -> None:
    metrics = {metric.arm: metric for metric in compute_metrics(_corpus())}
    direct = next(
        stratum
        for stratum in metrics[RouteArm.A_direct_only].strata
        if stratum.stratum == "confirmed"
    )
    assert direct.latency_p50_ms.value is None
    assert direct.latency_p50_ms.unavailable_reason == "call_rows_absent"


def test_metrics_are_per_stratum_and_sum_to_the_paired_cohort() -> None:
    metrics = {metric.arm: metric for metric in compute_metrics(_corpus())}
    for metric in metrics.values():
        assert sum(len(stratum.cells) for stratum in metric.strata) == 2


def test_unknown_is_separate_from_not_found_and_cost_names_its_basis() -> None:
    metrics = {metric.arm: metric for metric in compute_metrics(_corpus())}
    missing_base = next(
        stratum
        for stratum in metrics[RouteArm.B_parallel_base_x2].strata
        if stratum.stratum == "ambiguous"
    )
    captured_base = next(
        stratum
        for stratum in metrics[RouteArm.B_parallel_base_x2].strata
        if stratum.stratum == "confirmed"
    )
    assert missing_base.unknown_rate.numerator == 1
    assert missing_base.unknown_rate.denominator_name == "profiles_in_stratum"
    assert captured_base.recorded_cost_usd.value == 1.25
    assert captured_base.modeled_cost_usd.value == 1.5
    assert captured_base.cost_basis == ("recorded_parallel_usage",)


def test_source_origin_is_equality_only_and_strips_scheme_www() -> None:
    assert source_origin("https://www.sub.example.com/page") == "example.com"
