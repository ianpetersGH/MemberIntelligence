"""Phase 5.3 precision instrument acceptance tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from mip_contracts.enums import AnchorKind
from mip_watch import precision
from mip_watch.precision import (
    PrecisionMetric,
    load_precision_corpus,
    measure_precision,
    to_feed_quality_report,
)
from mip_watch.service import classify_and_route, match_hit


def _corpus():
    return load_precision_corpus(Path(__file__).parent / "fixtures/precision_corpus/corpus.json")


def test_precision_report_computes_per_anchor_kind_precision_and_recall_from_the_labeled_corpus() -> (
    None
):
    report = measure_precision(_corpus())
    expected = PrecisionMetric(
        true_positive=4,
        false_positive=0,
        false_negative=1,
        precision=1.0,
        recall=0.8,
    )
    assert report.corpus_size == 40
    assert report.per_anchor_kind == {kind: expected for kind in AnchorKind}
    assert report.routing_confusion == {
        "awareness->awareness": 10,
        "milestone->milestone": 5,
        "milestone->none": 5,
        "none->none": 20,
    }


def test_the_harness_runs_the_production_matcher_by_import() -> None:
    assert precision.MATCHER is match_hit
    assert precision.CLASSIFIER is classify_and_route


def test_retired_keyword_corpus_items_are_counted_by_their_multi_anchor_truth() -> None:
    corpus = _corpus()
    dnt = [item for item in corpus if item.item_id.endswith("-dnt")]
    assert len(dnt) == len(AnchorKind)
    assert all(item.should_match and item.expected_routing_class == "none" for item in dnt)
    report = measure_precision(corpus)
    assert all(metric.false_positive == 0 for metric in report.per_anchor_kind.values())


def test_the_report_carries_the_vocabulary_content_hash() -> None:
    report = measure_precision(_corpus())
    assert report.vocabulary_hash == precision.vocabulary_content_hash()
    assert len(report.vocabulary_hash) == 64
    assert len(report.corpus_hash) == 64


def test_phase88_quality_report_names_abstention_and_every_false_positive_review_row() -> None:
    report = measure_precision(_corpus())
    quality = to_feed_quality_report(
        report,
        report_id="phase88-watch-quality-v1",
        feed_id="recorded-watch-fixture",
        recorded_at=datetime(2026, 8, 8, tzinfo=UTC),
    )
    assert quality.true_positive == 20
    assert quality.false_positive == 0
    assert quality.abstained == 20
    assert quality.false_positive_item_ids == ()


def test_precision_metrics_are_explicitly_conditioned_on_the_secondary_control_anchor() -> None:
    report = measure_precision(_corpus())
    assert (
        report.metric_definition == "precision conditioned on the declared secondary control anchor"
    )


@pytest.mark.parametrize(
    "payload, error",
    [
        (
            '[{"id":"one","anchor_kind":"name_variant","anchor_value":"Alex","secondary_anchor_kind":"employer","secondary_anchor_value":"Acme","should_match":"false","expected_routing_class":"none"}]',
            "bool",
        ),
        (
            '[{"id":"one","anchor_kind":"unknown","anchor_value":"Alex","secondary_anchor_kind":"employer","secondary_anchor_value":"Acme","should_match":false,"expected_routing_class":"none"}]',
            "anchor_kind",
        ),
        (
            '[{"id":"same","anchor_kind":"name_variant","anchor_value":"Alex","secondary_anchor_kind":"employer","secondary_anchor_value":"Acme","should_match":false,"expected_routing_class":"none"},{"id":"same","anchor_kind":"name_variant","anchor_value":"Beth","secondary_anchor_kind":"employer","secondary_anchor_value":"Acme","should_match":false,"expected_routing_class":"none"}]',
            "duplicate",
        ),
    ],
)
def test_precision_corpus_rejects_string_booleans_unknown_routes_and_duplicate_ids(
    tmp_path: Path, payload: str, error: str
) -> None:
    corpus = tmp_path / "malformed.json"
    corpus.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError, match=error):
        load_precision_corpus(corpus)
