"""S9 replay report semantics and reachability checks."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from fixture_retrieval_replay import build_retrieval_replay_fixture

from mip_contracts.ids import RetrievalBatchId, RetrievalCallId
from mip_orchestrator.cli import retrieval_status
from mip_orchestrator.retrieval_replay import build_replay_report


class _FixtureReader:
    def __init__(self, fixture=None) -> None:
        fixture = fixture or build_retrieval_replay_fixture()
        self.batch_row = fixture.batch
        self.calls = {row.call_id: row for row in fixture.calls}
        self.events = {}
        for event in fixture.events:
            self.events.setdefault(event.call_id, []).append(event)
        self.results = {row.call_id: row for row in fixture.results}

    def batch(self, batch_id: RetrievalBatchId):
        return self.batch_row if batch_id == self.batch_row.batch_id else None

    def batch_calls(self, batch_id: RetrievalBatchId):
        return tuple(self.calls.values()) if batch_id == self.batch_row.batch_id else ()

    def call_result(self, call_id: RetrievalCallId):
        return self.results.get(call_id)

    def call_events(self, call_id: RetrievalCallId):
        return tuple(self.events.get(call_id, ()))

    def close(self) -> None:
        pass


def test_replay_fixture_reports_all_four_call_states() -> None:
    report = build_replay_report(_FixtureReader(), "batch-617-s2-replay").as_dict()
    assert report["calls"] == {
        "completed": 1,
        "failed": 1,
        "outcome_unknown": 1,
        "never_dispatched": 1,
    }
    assert report["cost"] == {"computed": "0.02", "provider_reported": None}
    assert {row["reason"] for row in report["irrecoverable"]} == {
        "protocol_invalid",
        "no_final_capture",
    }


def test_replay_reports_historical_failed_call_shape_without_zeroing_recovery() -> None:
    """Twelve invalid captures and two absent captures stay distinct gaps."""
    original = build_retrieval_replay_fixture()
    failed = original.calls_by_status[
        next(status for status in original.calls_by_status if status.value == "failed")
    ]
    failed_events = tuple(event for event in original.events if event.call_id == failed.call_id)
    failed_result = next(result for result in original.results if result.call_id == failed.call_id)
    calls = tuple(
        failed.model_copy(
            update={
                "call_id": f"call-history-{index}",
                "subject_ref": f"profile-history-{index}",
            }
        )
        for index in range(14)
    )
    events = tuple(
        event.model_copy(
            update={"event_id": f"{event.event_id}-{index}", "call_id": calls[index].call_id}
        )
        for index in range(14)
        for event in failed_events
    )
    results = tuple(
        failed_result.model_copy(
            update={"result_id": f"result-history-{index}", "call_id": calls[index].call_id}
        )
        for index in range(12)
    )
    fixture = replace(
        original,
        batch=original.batch.model_copy(
            update={"total_calls": 14, "completed_calls": 0, "failed_calls": 14}
        ),
        calls=calls,
        events=events,
        results=results,
    )
    report = build_replay_report(
        _FixtureReader(fixture),
        str(fixture.batch.batch_id),
        promotion_report={
            "accepted_facts": 7,
            "dispositions": {"anchored": 2, "already_confirmed": 1},
            "anchors_by_class": {"employment": 3},
            "evidence_records": 4,
        },
    ).as_dict()
    assert report["calls"] == {
        "completed": 0,
        "failed": 14,
        "outcome_unknown": 0,
        "never_dispatched": 0,
    }
    assert [row["reason"] for row in report["irrecoverable"]].count("protocol_invalid") == 12
    assert [row["reason"] for row in report["irrecoverable"]].count("no_final_capture") == 2
    assert report["recovered"] == {
        "facts": 7,
        "identities": 3,
        "anchors": 3,
        "evidence_records": 4,
    }


def test_replay_cli_reads_primary_promotion_aggregate(monkeypatch) -> None:
    reader = _FixtureReader()
    primary = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(retrieval_status, "_open_store", lambda: reader)
    monkeypatch.setattr(
        retrieval_status, "build_foundation", lambda: SimpleNamespace(store=primary)
    )
    monkeypatch.setattr(
        retrieval_status,
        "promotions_report",
        lambda store, batch_id: {
            "accepted_facts": 1,
            "dispositions": {"anchored": 1},
            "anchors_by_class": {"employment": 2},
            "evidence_records": 3,
        },
    )
    out = StringIO()
    assert (
        retrieval_status.cmd_retrieval_replay_report(
            SimpleNamespace(batch_id="batch-617-s2-replay"), out
        )
        == 0
    )
    assert json.loads(out.getvalue())["recovered"] == {
        "facts": 1,
        "identities": 1,
        "anchors": 2,
        "evidence_records": 3,
    }


def test_replay_report_is_byte_stable() -> None:
    reader = _FixtureReader()
    first = build_replay_report(reader, "batch-617-s2-replay").as_dict()
    second = build_replay_report(reader, "batch-617-s2-replay").as_dict()
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_replay_report_has_no_provider_or_writer_imports() -> None:
    source = Path(__file__).parents[1] / "src/mip_orchestrator/retrieval_replay.py"
    tree = ast.parse(source.read_text())
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    imported.update(
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    )
    assert not any("provider" in name or "service" in name or "writer" in name for name in imported)
