"""The retention command is a read-only, explicit preview surface."""

from __future__ import annotations

import argparse
from io import StringIO
from types import SimpleNamespace

from mip_contracts.retention import ArtifactClass, RetentionPreview
from mip_contracts.testing import InMemoryStore
from mip_orchestrator.cli import build_parser
from mip_orchestrator.cli import cadence as cadence_cli


def test_retention_parser_exposes_no_mutating_action() -> None:
    parser = build_parser()
    commands = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    retention = commands.choices["retention"]

    assert {
        action.dest
        for action in retention._actions
        if action.dest not in {"help", argparse.SUPPRESS}
    } == set()


def test_retention_command_prints_explicit_zero_classes_and_unavailable_measurement(
    monkeypatch,
) -> None:
    store = InMemoryStore()
    output = StringIO()
    monkeypatch.setattr(
        cadence_cli,
        "build_foundation",
        lambda **_kwargs: SimpleNamespace(store=store),
    )

    assert cadence_cli.cmd_retention(SimpleNamespace(config=None), output) == 0

    rendered = output.getvalue()
    for artifact_class in ArtifactClass:
        assert f"class={artifact_class.value} retained=0 current_bytes=unavailable" in rendered
    assert "growth_90d_bytes=unavailable" in rendered
    assert "projected_12_month_bytes=unavailable" in rendered
    assert (
        "measured_storage captured_source_bytes=unavailable "
        "canonical_relation_bytes=unavailable unallocated_relation_bytes=unavailable "
        "measured_scope_bytes=unavailable"
    ) in rendered
    assert "in-memory store has no PostgreSQL relation-size measurement" in rendered
    assert store.audit == []


def test_retention_command_prints_relation_overhead_when_live_tables_are_empty(
    monkeypatch,
) -> None:
    preview = RetentionPreview(
        at="2026-09-09T12:00:00Z",
        decisions=(),
        retained_by_class={artifact_class: 0 for artifact_class in ArtifactClass},
        disposal_eligible=0,
        protected_by_live_reference=0,
        current_bytes_by_class={artifact_class: 0 for artifact_class in ArtifactClass},
        captured_source_bytes=0,
        canonical_relation_bytes=16_384,
        unallocated_relation_bytes=16_384,
        storage_measurement_detail="PostgreSQL empty-table relation measurement",
        indefinite_classes=("accepted_evidence", "useful_history"),
    )
    monkeypatch.setattr(
        cadence_cli,
        "build_foundation",
        lambda **_kwargs: SimpleNamespace(store=InMemoryStore()),
    )
    monkeypatch.setattr(cadence_cli, "preview_retention", lambda _foundation: preview)
    output = StringIO()

    assert cadence_cli.cmd_retention(SimpleNamespace(config=None), output) == 0

    rendered = output.getvalue()
    assert "allocated_current_bytes=0" in rendered
    assert (
        "measured_storage captured_source_bytes=0 canonical_relation_bytes=16384 "
        "unallocated_relation_bytes=16384 measured_scope_bytes=16384"
    ) in rendered


def test_retention_command_prints_current_references_for_unclassified_subject(
    monkeypatch,
) -> None:
    subject = "first_party_record:territorial_deed:shared"
    preview = RetentionPreview(
        at="2026-09-09T12:00:00Z",
        decisions=(),
        unclassified_subjects=(subject,),
        current_live_reference_counts={subject: 2},
        retained_by_class={
            artifact_class: int(artifact_class is ArtifactClass.useful_history)
            for artifact_class in ArtifactClass
        },
        disposal_eligible=0,
        protected_by_live_reference=0,
        storage_measurement_detail="unavailable fixture",
        indefinite_classes=("accepted_evidence", "useful_history"),
    )
    monkeypatch.setattr(
        cadence_cli,
        "build_foundation",
        lambda **_kwargs: SimpleNamespace(store=InMemoryStore()),
    )
    monkeypatch.setattr(cadence_cli, "preview_retention", lambda _foundation: preview)
    output = StringIO()

    assert cadence_cli.cmd_retention(SimpleNamespace(config=None), output) == 0

    assert (
        f"retained subject={subject} class=useful_history "
        "classification=unrecorded-default current_live_references=2"
    ) in output.getvalue()
