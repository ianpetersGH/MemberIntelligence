"""Tests for the monitor fixture corpus and recorded probe replay (Issue #93 M6)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mip_contracts.enums import DateStatus
from mip_watch.monitor import (
    DEFAULT_PINNED_CLOCK,
    ExpectedRow,
    ProducedRow,
    RecordedMonitorProbe,
    load_monitor_corpus,
)


def test_every_expected_row_is_produced_and_nothing_else() -> None:
    """The central acceptance test: probe replay yields all expected rows and nothing else."""
    corpus = load_monitor_corpus()
    probe = RecordedMonitorProbe(corpus=corpus, pinned_clock=DEFAULT_PINNED_CLOCK)
    produced = probe.replay()

    assert len(produced) == len(corpus.expected), (
        f"Expected {len(corpus.expected)} rows, produced {len(produced)}"
    )

    produced_by_id: dict[str, ProducedRow] = {row.id: row for row in produced}
    expected_by_id: dict[str, ExpectedRow] = {row.id: row for row in corpus.expected}

    # Set of produced IDs must exactly match expected IDs: nothing missing, nothing extra
    assert set(produced_by_id.keys()) == set(expected_by_id.keys()), (
        f"Produced IDs mismatch: {set(produced_by_id.keys()) ^ set(expected_by_id.keys())}"
    )

    for row_id, expected in expected_by_id.items():
        actual = produced_by_id[row_id]
        assert actual.disposition == expected.disposition, (
            f"Row {row_id}: disposition {actual.disposition!r} != {expected.disposition!r}"
        )
        assert actual.routing_class == expected.routing_class, (
            f"Row {row_id}: routing_class {actual.routing_class!r} != {expected.routing_class!r}"
        )
        assert actual.urgency == expected.urgency, (
            f"Row {row_id}: urgency {actual.urgency!r} != {expected.urgency!r}"
        )
        assert actual.timing == expected.timing, (
            f"Row {row_id}: timing {actual.timing!r} != {expected.timing!r}"
        )
        assert actual.date_status == expected.date_status, (
            f"Row {row_id}: date_status {actual.date_status!r} != {expected.date_status!r}"
        )
        assert actual.first_seen_only == expected.first_seen_only, (
            f"Row {row_id}: first_seen_only {actual.first_seen_only} != {expected.first_seen_only}"
        )
        if expected.source_url is not None:
            assert actual.source_url == expected.source_url, (
                f"Row {row_id}: source_url {actual.source_url!r} != {expected.source_url!r}"
            )


def test_every_negative_case_in_spec_has_an_explicit_row() -> None:
    """Every negative case mandated by M6 and AGENT-PROTOCOL §7 is seeded."""
    corpus = load_monitor_corpus()
    expected_by_id = corpus.expected_by_id

    # 1. namesake story from another household's run (refused_subject_binding)
    assert expected_by_id["namesake_other_household"].disposition == "refused_subject_binding"

    # 2. same page from R4 and RETRIEVAL (raw_hits_duplicate)
    assert expected_by_id["duplicate_r4_retrieval"].disposition == "raw_hits_duplicate"

    # 3. syndicated repeat with a different URL (repeats)
    assert expected_by_id["syndicated_repeat"].disposition == "repeats"

    # 4. run with outcome=refused (probe failure)
    assert expected_by_id["run_refused"].disposition == "probe_failure"

    # 5. retrieval RetrievalOutcomeUnknown frame (outage)
    assert expected_by_id["retrieval_outage"].disposition == "outage"

    # 6. a CONTRADICTED claim (never an observation)
    assert expected_by_id["contradicted_claim"].disposition == "never_an_observation"

    # 7. a claim without source_url (never an observation)
    assert expected_by_id["claim_missing_source_url"].disposition == "never_an_observation"


def test_monitor_corpus_rejects_duplicate_ids(tmp_path: Path) -> None:
    """The corpus loader rejects duplicate expected row IDs."""
    malformed_expected = [
        {"id": "duplicate_id", "disposition": "observation"},
        {"id": "duplicate_id", "disposition": "outage"},
    ]

    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    (corpus_dir / "anchors.json").write_text("[]", encoding="utf-8")
    (corpus_dir / "expected.json").write_text(json.dumps(malformed_expected), encoding="utf-8")
    (corpus_dir / "manifest.json").write_text(
        json.dumps({"label": "recorded_fixture", "files": ["anchors.json", "expected.json"]}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicate monitor corpus id"):
        load_monitor_corpus(corpus_dir)


def test_monitor_corpus_rejects_unknown_dispositions(tmp_path: Path) -> None:
    """The corpus loader rejects unknown dispositions."""
    malformed_expected = [
        {"id": "valid_id", "disposition": "arbitrary_unknown_disposition"},
    ]

    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    (corpus_dir / "anchors.json").write_text("[]", encoding="utf-8")
    (corpus_dir / "expected.json").write_text(json.dumps(malformed_expected), encoding="utf-8")
    (corpus_dir / "manifest.json").write_text(
        json.dumps({"label": "recorded_fixture", "files": ["anchors.json", "expected.json"]}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="unknown disposition"):
        load_monitor_corpus(corpus_dir)


def test_monitor_corpus_manifest_labels_every_fixture_recorded() -> None:
    """Recorded replay cannot silently incorporate an unlabeled fixture input."""
    corpus = load_monitor_corpus()
    manifest = json.loads((corpus.corpus_dir / "manifest.json").read_text(encoding="utf-8"))
    fixture_files = {
        file.relative_to(corpus.corpus_dir).as_posix()
        for file in corpus.corpus_dir.rglob("*.json")
        if file.name != "manifest.json"
    }

    assert manifest["label"] == "recorded_fixture"
    assert set(manifest["files"]) == fixture_files


def test_monitor_corpus_protects_against_invented_time() -> None:
    """Protected surface: occurred_at must never be supplied by datetime.now()."""
    corpus = load_monitor_corpus()
    probe = RecordedMonitorProbe(corpus=corpus, pinned_clock=DEFAULT_PINNED_CLOCK)
    produced = {row.id: row for row in probe.replay()}

    # M2 carries an undated source as first-seen time and labels that basis honestly.
    undated_row = produced["honour_undated"]
    assert undated_row.date_status == DateStatus.undated.value
    assert undated_row.occurred_at == DEFAULT_PINNED_CLOCK
    assert undated_row.timing == "time_unknown"
    assert undated_row.first_seen_only is True

    # Dated source has occurred_at grounded strictly in source_date
    dated_row = produced["appointment"]
    assert dated_row.occurred_at == datetime(2026, 8, 1, tzinfo=UTC)
    assert dated_row.timing == "same_day"
    assert dated_row.first_seen_only is False


def test_monitor_corpus_protects_subject_binding() -> None:
    """Protected surface: namesake story from household B must not become household A's event."""
    corpus = load_monitor_corpus()
    probe = RecordedMonitorProbe(corpus=corpus, pinned_clock=DEFAULT_PINNED_CLOCK)
    produced = {row.id: row for row in probe.replay()}

    namesake = produced["namesake_other_household"]
    assert namesake.disposition == "refused_subject_binding"
    assert namesake.household_id != str(probe.primary_household_id)


def test_monitor_corpus_protects_deduplication_across_routes() -> None:
    """Protected surface: one event per underlying story across routes."""
    corpus = load_monitor_corpus()
    probe = RecordedMonitorProbe(corpus=corpus, pinned_clock=DEFAULT_PINNED_CLOCK)
    produced = {row.id: row for row in probe.replay()}

    # Exactly one observation for the CEO appointment
    assert produced["appointment"].disposition == "observation"
    # Same page from retrieval rejected as raw_hits_duplicate
    assert produced["duplicate_r4_retrieval"].disposition == "raw_hits_duplicate"
    # Syndicated repeat across different URL rejected as repeats
    assert produced["syndicated_repeat"].disposition == "repeats"


def test_divorce_vocabulary_is_ordinary_awareness_proving_no_veto() -> None:
    """Watch-path keyword veto is absent: divorce story is admitted as ordinary awareness."""
    corpus = load_monitor_corpus()
    probe = RecordedMonitorProbe(corpus=corpus, pinned_clock=DEFAULT_PINNED_CLOCK)
    produced = {row.id: row for row in probe.replay()}

    divorce = produced["divorce_sourced_date"]
    assert divorce.disposition == "observation"
    assert divorce.routing_class == "awareness"
    assert divorce.urgency == "ordinary"
    assert divorce.timing == "same_day"
